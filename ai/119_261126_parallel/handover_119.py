"""handover_119.py — 人工接手相關的共用工具（2026-12-01）。

1. 處理模式（model）
   案件的 model 欄位記錄目前這通電話是誰在處理：
     "AI"    AI 受理中（預設）
     "human" 真人受理員已接手（收到第一句 /observe 時切換，之後不會切回）
   /observe 餵進來的每一句，在 transcript 裡也帶 "model": "human"。

2. 受理員手動啟動 AI 更新（可一併換案類）後「還沒問到的 SOP 題目」
   題目與題號來自 scripts/CaseTypeQA.xlsx「次案類問題」，
   已答／待問的判斷沿用 case.to_dict() 算好的 sop_element_ids（見 sop_element_id_119.py）：
     - 有題目表的次案類（火警、救護大部分、緊急救援、災害）：sop_element_ids 裡值為「待問」的題目
     - 沒有題目表的次案類（例如瓦斯漏氣、還沒照 xlsx 改寫的救護次案類）：
       xlsx 列出、但 sop_element_ids 裡沒有答案的題目
   檢舉投訴、其他案類不在 xlsx 裡，沒有題目清單。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Dict, List, Mapping, Optional

from sop_element_id_119 import PENDING_ANSWER, _XLSX, _SHEET, _number_text, case_type_key

MODEL_AI = "AI"
MODEL_HUMAN = "human"

# 受理員可以手動指定的主案類
MANUAL_MAIN_CATEGORIES = ("救護", "火警", "緊急救援", "災害", "檢舉投訴", "其他案類")
# 這幾個主案類的次案類要對得上 CaseTypeQA.xlsx（其餘主案類的次案類不檢查）
_CHECKED_MAINS = ("救護", "火警", "緊急救援", "災害")


@lru_cache(maxsize=1)
def _question_rows() -> Dict[str, List[Dict[str, str]]]:
    """xlsx「次案類問題」→ {次案類: [{code, element, question, kind}, ...]}，照題號排序。"""
    from openpyxl import load_workbook

    workbook = load_workbook(str(_XLSX), read_only=True, data_only=True)
    try:
        sheet = workbook[_SHEET]
        rows = sheet.iter_rows(values_only=True)
        header = [str(cell or "").strip() for cell in next(rows, ())]
        col = {name: header.index(name) for name in ("次案類編號", "次案類", "題號", "關鍵要素", "問句", "類型")
               if name in header}
        out: Dict[str, List[Dict[str, str]]] = {}
        for row in rows:
            if not row or row[col["次案類編號"]] is None:
                continue
            subtype = str(row[col["次案類"]] or "").strip()
            element = str(row[col["關鍵要素"]] or "").strip()
            if not subtype or not element:
                continue
            code = f"{_number_text(row[col['次案類編號']])}-{_number_text(row[col['題號']])}"
            out.setdefault(subtype, []).append({
                "code": code,
                "element": element,
                "question": str(row[col["問句"]] or "").strip() if "問句" in col else "",
                "kind": str(row[col["類型"]] or "").strip() if "類型" in col else "",
            })
        for items in out.values():
            items.sort(key=lambda item: _question_no(item["code"]))
        return out
    finally:
        workbook.close()


def _question_no(code: str) -> int:
    try:
        return int(code.rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return 10**9


def known_subtypes() -> List[str]:
    """xlsx 裡所有「主案類-次案類」鍵。"""
    return list(_question_rows().keys())


def validate_manual_category(main: str, sub: Optional[str]) -> Optional[str]:
    """檢查受理員指定的案類；找得到回 None，找不到回說明（呼叫端會保留原案類）。"""
    if main not in MANUAL_MAIN_CATEGORIES:
        return f"主案類「{main}」不在可選清單：{'／'.join(MANUAL_MAIN_CATEGORIES)}"
    if not sub:
        return None
    if main == "檢舉投訴":
        from complaint_flow_119 import (
            SUB_DANGEROUS, SUB_DUTY, SUB_EMS, SUB_FIRE_SAFETY, SUB_FIREWORKS, SUB_LPG, SUB_OTHER,
        )

        choices = (SUB_FIREWORKS, SUB_LPG, SUB_FIRE_SAFETY, SUB_DANGEROUS, SUB_EMS, SUB_DUTY, SUB_OTHER)
        if sub not in choices:
            return f"「檢舉投訴」沒有次案類「{sub}」。可選：{'／'.join(choices)}"
        return None
    if main not in _CHECKED_MAINS:
        # 其他案類沒有次案類清單，照收
        return None
    key = case_type_key(main, sub)
    if key not in _question_rows():
        choices = [k.split("-", 1)[1] for k in _question_rows() if k.startswith(main + "-")]
        return f"「{main}」沒有次案類「{sub}」。可選：{'／'.join(choices)}"
    return None


def sop_question_status(case: Mapping[str, Any]) -> Dict[str, Any]:
    """換案類後給受理員看的題目狀態：

    {
      "case_type": "救護-車禍" | None,
      "pending":  [{"code", "element", "question"}, ...]   還沒問到／還沒答案的題目（照題號）
      "answered": [{"code", "element", "answer"}, ...]     已經有答案的題目
      "note":     說明（沒有題目清單時）
    }
    """
    subtype = case_type_key(case.get("main_category"), case.get("sub_category"))
    status: Dict[str, Any] = {"case_type": subtype, "pending": [], "answered": [], "note": ""}
    if not subtype:
        status["note"] = "次案類未定，請一併指定次案類才有題目清單"
        return status
    rows = _question_rows().get(subtype)
    if not rows:
        status["note"] = f"「{subtype}」沒有 SOP 題目表"
        return status
    from sop_element_id_119 import _ordered_element_ids, load_element_index

    ids: Mapping[str, str] = case.get("sop_element_ids") or {}
    # 有題目表的次案類：sop_element_ids 會把要問的題目標成「待問」，沒標的就是不用問（條件不成立）；
    # 沒有題目表的次案類只列出已答的，xlsx 其餘題目都當成還沒問
    ordered = _ordered_element_ids(dict(case), subtype, load_element_index()) is not None
    for item in rows:
        answer = ids.get(item["code"])
        if answer is not None and answer != PENDING_ANSWER:
            status["answered"].append({"code": item["code"], "element": item["element"], "answer": answer})
        elif answer == PENDING_ANSWER or not ordered:
            status["pending"].append({"code": item["code"], "element": item["element"],
                                      "question": item["question"]})
    return status
