"""
report_case_119.py
━━━━━━━━━━━━━━━━━━
回報流程用來對上既有案件：打案件查詢 API（POST /api/Case/Lookup）。

網址、token、逾時秒數都跟地址驗證共用同一組設定（同一台主機，見 location_validation_119.py）：
主位址連線被拒、HTTP 錯誤或回應格式不對時改打備用位址；等滿逾時秒數都沒回應就直接放棄。

查詢條件（報案人講的案號、代號、地址＋案類）由 LLM 從報案人的話挑出來，
見 LLMExtractor119.extract_report_lookup。API 不會自己拆報案人的整句話。

代號是帶隊官還是車輛，由程式對名單決定，不靠 LLM（11/23 使用者決定）。
原因：查詢 API 要每個條件都符合，同一個代號帶隊官、車輛兩格都送，其中一格對不上就整筆查不到
（11/23 實測 582ed0f6：「大觀6號」是分隊長，多送了車輛「大觀6」就查不到）。
"""

from __future__ import annotations

import csv
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.request import Request, urlopen

from location_validation_119 import (
    DEFAULT_ADDRCHECK_BASE_URL,
    DEFAULT_ADDRCHECK_FALLBACK_URL,
    _addrcheck_token,
)
from sop_utils_119 import unit_code_to_digits

CASE_LOOKUP_PATH = "/api/Case/Lookup"

# 11/06 廠商版本的模擬案件。改接真正的查詢後已經沒有用到，要不要刪由使用者決定（11/19）。
SIMULATED_REPORT_CASE: Dict[str, str] = {
    "time": "14:32",
    "address": "新北市板橋區文化路一段100號",
    "case_category": "燒燙傷",
}


# 消防局給的兩份代號名單（檔名日期 115/05/13）。換新版名單時，用同檔名覆蓋，或改這兩個檔名。
_SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
UNIT_CODES_FILE = "本局各單位代號1150513.xlsx"   # 人員代號（大隊長、中隊長、分隊長、小隊長……）
CAR_CODES_FILE = "所有車輛代號1150513.csv"       # 車輛代號，一列一個


@lru_cache(maxsize=1)
def _load_unit_codes() -> Tuple[Dict[str, str], Set[str]]:
    """
    讀兩份名單，回傳（人員代號, 車輛代號）。
    - 人員代號：{拿掉「號」的代號: 名單上的寫法}，例如 {"大觀6": "大觀6號", "海山116": "海山116"}
    - 車輛代號：名單上的寫法，例如 {"大觀11", "大觀FF"}

    人員名單的讀法（11/23 使用者說明）：單位後面整列空白的都是分隊，不是沒有代號，
    而是號碼跟上面有填的分隊（板橋）一樣，只有分隊長、小隊長、單位＋號碼這幾欄。
    所以「大觀」那列空白，代表有大觀6號（分隊長）、大觀7～10號（小隊長）、大觀101、大觀121。
    局長、科長、人名這些不是「單位名＋號碼」的不收。

    名單讀不到時回傳兩份空的，代號會照「兩份名單都沒有」處理（帶隊官、車輛各查一次）。
    """
    try:
        import openpyxl

        rows = list(
            openpyxl.load_workbook(_SCRIPTS_DIR / UNIT_CODES_FILE, data_only=True)
            .worksheets[0]
            .iter_rows(min_row=2, values_only=True)
        )
        with open(_SCRIPTS_DIR / CAR_CODES_FILE, encoding="utf-8-sig") as f:
            cars = {row[0].strip() for row in csv.reader(f) if row and row[0].strip()}
    except Exception as exc:
        print(f"[report_case_119] 代號名單讀不到：{exc}")
        return {}, set()

    def codes_in(cells) -> List[str]:
        """一格可能有兩個代號（換行隔開）；只留「單位名＋號碼」這種寫法的。"""
        found = []
        for cell in cells:
            for code in str(cell or "").split():
                if re.fullmatch(r"[一-龥]+\d+號?", code):
                    found.append(code)
        return found

    # 分隊的範本：第一個有填分隊長（O 欄）的單位，取它 O～T 欄的號碼（6號、7號……101、121）
    branch_numbers: List[str] = []
    for row in rows:
        if row[0] and row[14]:
            unit = str(row[0]).strip()
            branch_numbers = [code[len(unit):] for code in codes_in(row[14:20])]
            break

    people: List[str] = []
    for row in rows:
        unit = str(row[0] or "").strip()
        if not unit:
            continue
        if any(row[1:]):
            people += codes_in(row[1:])
        else:
            people += [unit + number for number in branch_numbers]
    return {unit_code_to_digits(code): code for code in people}, cars


@lru_cache(maxsize=1)
def _listed_unit_code_pattern() -> Optional["re.Pattern[str]"]:
    """找「名單上的單位名＋號碼」的規則；號碼可以是阿拉伯數字、中文數字或軍語念法。"""
    people, cars = _load_unit_codes()
    names = set()
    for code in [*people, *cars]:
        m = re.fullmatch(r"([一-龥]+)\d+", code)
        if m:
            names.add(m.group(1))
    if not names:
        return None
    # 長的單位名排前面，「土城機器人2」才不會只對到「土城」
    alternation = "|".join(sorted(names, key=len, reverse=True))
    return re.compile(rf"(?:{alternation})[洞么拐勾零〇一二兩三四五六七八九十百千\d]+號?")


def find_listed_unit_code(caller_text: str) -> Optional[str]:
    """
    從報案人的原話找名單上有的代號，回傳原話裡的寫法（例：「南雅七三」）；找不到回 None。
    講了好幾個時取最後講的那個。
    代號不能只靠 LLM 挑：用中文數字、軍語念的代號，LLM 會當成地址
    （11/23 實測 9348daa7：「我這邊是南雅七三」被挑成地址，查不到）。
    只認名單上有的，避免把「林口三井」這種話當成代號；名單沒有的代號仍由 LLM 挑。
    """
    pattern = _listed_unit_code_pattern()
    if pattern is None:
        return None
    people, cars = _load_unit_codes()
    found = None
    for m in pattern.finditer(re.sub(r"[ \t]+", "", caller_text or "")):
        code = unit_code_to_digits(m.group(0))
        if code in people or code in cars:
            found = m.group(0)
    return found


def unit_code_as_listed(spoken_code: str) -> str:
    """把報案人講的代號換成名單上的寫法（「大觀六號」→「大觀6號」、「南雅七三」→「南雅73」）。"""
    code = unit_code_to_digits(spoken_code)
    people, _ = _load_unit_codes()
    return people.get(code, code)


def _merge_lookup_results(results: List[Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """
    把帶隊官、車輛各查一次的兩個結果合成一個，格式跟 API 的回應一樣。
    同一件案件只算一次；合起來 0 件算查不到、1 件算找到、2 件以上算多筆符合
    （兩邊各查到不同案件時，就會變成 2 件，讓報案人選，11/23 使用者決定）。
    兩次都連不上 API 時回 None。
    """
    if all(result is None for result in results):
        return None
    cases: Dict[str, Dict[str, Any]] = {}
    for result in results:
        result = result or {}
        found = [result["case"]] if result.get("case") else result.get("candidates") or []
        for case in found:
            cases.setdefault(str(case.get("caseNo")), case)
    if not cases:
        return {"reason": "not_found", "case": None, "candidates": []}
    if len(cases) == 1:
        return {"reason": "found", "case": next(iter(cases.values())), "candidates": []}
    return {"reason": "ambiguous", "case": None, "candidates": list(cases.values())}


def lookup_report_case(query: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """
    用查詢條件找案件，回傳 API 格式的回應；連不上 API 時回 None。

    query 可帶的欄位：caseNo（案號）、code（報案人講的代號，帶隊官或車輛都放這格）、
    address（地址，後面可接案類，例如「板橋區南雅南路車禍」）。

    代號先把尾巴的號碼換成阿拉伯數字（含軍語念法），再對名單決定怎麼送（11/23 使用者決定）：
    - 人員名單有 → 只當帶隊官送。跟車輛同號的（北海12 等 5 個）也以人員名單為準
    - 否則車輛名單有 → 只當車輛送
    - 兩份名單都沒有（聽錯字、名單太舊）→ 當帶隊官、當車輛同時各查一次，結果合起來

    回應主要看：
    - reason：found（找到唯一一件）、ambiguous（多筆符合）、not_found（查不到）
    - case：找到的那件，含 caseNo、caseDT（時間）、caseType（例如「火警-查看案件」）、address
    - candidates：多筆符合時的候選案件
    """
    others = {key: value for key, value in query.items() if key != "code"}
    if others.get("address"):
        # API 只認「地址＋案類」，尾巴多了「案件」會整串被當成地址而查不到
        # （11/23 實測：「南雅南路2段15號火警案件」查不到，「南雅南路2段15號火警」查得到）
        others["address"] = re.sub(r"的?案件$", "", others["address"])
    code = unit_code_to_digits(query.get("code"))
    if not code:
        return _post_case_lookup(others)
    people, cars = _load_unit_codes()
    if code in people:
        return _post_case_lookup({**others, "leader": people[code]})
    if code in cars:
        return _post_case_lookup({**others, "carName": code})
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            _post_case_lookup,
            [{**others, "leader": code}, {**others, "carName": code}],
        ))
    return _merge_lookup_results(results)


def _post_case_lookup(query: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """
    打一次案件查詢 API，回傳原始回應；主、備用位址都打不通時回 None。
    query 是 API 認得的欄位：caseNo（案號）、leader（帶隊官）、carName（車輛代號）、address。
    """
    base = os.getenv("ADDRCHECK_API_URL", DEFAULT_ADDRCHECK_BASE_URL).rstrip("/")
    bases = [base]
    fallback = os.getenv("ADDRCHECK_API_FALLBACK_URL", DEFAULT_ADDRCHECK_FALLBACK_URL).rstrip("/")
    if fallback and fallback != base:
        bases.append(fallback)
    try:
        timeout = float(os.getenv("ADDRCHECK_API_TIMEOUT", "2.5"))
    except ValueError:
        timeout = 2.5
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = _addrcheck_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for base in bases:
        request = Request(
            f"{base}{CASE_LOOKUP_PATH}",
            data=json.dumps(query, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if isinstance(payload, dict):
                return payload
        except Exception as exc:
            timed_out = isinstance(exc, TimeoutError) or isinstance(
                getattr(exc, "reason", None), TimeoutError
            )
            if timed_out:
                return None
    return None
