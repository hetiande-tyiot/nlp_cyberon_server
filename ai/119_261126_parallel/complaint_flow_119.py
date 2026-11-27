"""
complaint_flow_119.py
━━━━━━━━━━━━━━━━━━━━━
119 檢舉投訴（陳情）流程用的關鍵詞、問句與欄位。

規格：(all)檢舉投訴垂片規格_關鍵要素與問句_1113(改).xlsx（01-檢舉投訴垂片），使用者 11/25 決定的問法：
- 報案人講到檢舉、投訴、陳情就直接判檢舉投訴，不等主案類模型。
- 判定後先固定問投訴項目（ITEM_QUESTION），從回答定次案類。
- 次案類的問題比照回報：一句「請您提供要投訴的內容，」接上該次案類要講的項目
  （項目取自 xlsx 各次案類的關鍵要素），沒講完再請報案人接著說。
- 救護、服勤紀律（投訴人員態度）不問，直接轉真人（xlsx J11「要確認案件、人員，直接轉人工」）。
- 結尾照 xlsx J12 的順序：姓名聯繫方式 → E-MAIL → 需要回覆 → 回覆方式 → 補充 → 結語。
"""

from __future__ import annotations

import re
from typing import Dict, Optional, Tuple

COMPLAINT_MAIN = "檢舉投訴"

# 主案類硬規則：講到這些詞就判檢舉投訴。「反應／反映」不收：救護常講「叫他沒有反應」。
COMPLAINT_MAIN_KEYWORDS: Tuple[str, ...] = ("檢舉", "投訴", "陳情", "我要抱怨")
# 前面是否定詞就不算（「不是要檢舉」）
_NEGATED = re.compile(r"(不是要|不是|不要|沒有要|不用)$")

ITEM_QUESTION = "請問你要投訴的項目是什麼？是爆竹煙火、瓦斯行還是消防安全？"

SUB_FIREWORKS = "爆竹煙火"
SUB_LPG = "液化石油氣鋼瓶"
SUB_FIRE_SAFETY = "消防安全"
SUB_DANGEROUS = "危險物品"
SUB_EMS = "救護"
SUB_DUTY = "服勤紀律"
SUB_OTHER = "其它"

# 投訴人員態度：不問，直接轉真人
TRANSFER_SUBS: Tuple[str, ...] = (SUB_EMS, SUB_DUTY)

# 從投訴項目的回答定次案類。順序就是優先順序：
# 人員先比（「消防人員態度很差」不能被「消防」帶到消防安全），再比物品，最後才是消防安全。
# 詞取自 xlsx 承辦意見 J6 與歷史錄音常見講法。
SUB_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (SUB_EMS, (
        "救護人員", "救護員", "救護車", "EMT", "emt", "不幫我送醫", "不送醫", "沒有送醫",
    )),
    (SUB_DUTY, (
        "消防人員", "消防員", "消防隊員", "隊員", "打火兄弟", "態度很差", "態度不好", "態度差",
        "服務態度", "服勤",
    )),
    (SUB_FIREWORKS, (
        "鞭炮", "爆竹", "煙火", "煙花", "沖天炮", "放炮", "炮竹", "烟火", "烟花",
    )),
    (SUB_LPG, (
        "瓦斯", "鋼瓶", "液化石油氣", "桶裝", "瓦斯桶", "瓦斯罐",
    )),
    (SUB_DANGEROUS, (
        "危險物品", "化學品", "化學藥品", "易燃物", "汽油", "油桶",
    )),
    (SUB_FIRE_SAFETY, (
        "消防安全", "消防設備", "滅火器", "消防栓", "灑水", "撒水", "警報器", "偵煙", "火警探測",
        "逃生", "安全門", "防火門", "防火巷", "雜物", "堆東西", "堆放", "樓梯間", "緊急照明",
        "避難", "出口", "消防",
    )),
)

DETAIL_PREFIX = "請您提供要投訴的內容，"
# 各次案類要講的項目（xlsx 該次案類的關鍵要素）。爆竹煙火是使用者 11/25 給的句子。
DETAIL_QUESTIONS: Dict[str, str] = {
    SUB_FIREWORKS: DETAIL_PREFIX + "包含地點、目前是否還在放",
    SUB_LPG: DETAIL_PREFIX + "包含地點、店名、瓦斯桶是放在車上還是店裡",
    SUB_FIRE_SAFETY: DETAIL_PREFIX + "包含地點、場所名稱、是什麼問題",
    SUB_DANGEROUS: DETAIL_PREFIX + "包含地點、場所名稱、是什麼物品",
    SUB_OTHER: DETAIL_PREFIX + "包含地點、發生什麼事",
}
# 問句裡列的項目要記在哪些欄位（「地點」看地址；「是什麼問題／物品／發生什麼事」看投訴內容，
# 回答本身就是內容，一定有）。都有值就不再請報案人接著說。
DETAIL_FIELDS: Dict[str, Tuple[str, ...]] = {
    SUB_FIREWORKS: ("complaint_ongoing",),
    SUB_LPG: ("complaint_place_name", "cylinder_location"),
    SUB_FIRE_SAFETY: ("complaint_place_name",),
    SUB_DANGEROUS: ("complaint_place_name",),
    SUB_OTHER: (),
}

CONTINUE_QUESTION = "請您接著說"
MAX_CONTINUE = 3

ADDRESS_QUESTIONS: Tuple[str, ...] = (
    "請問要投訴的地點在哪裡？請告訴我詳細地址。",
    "請再告訴我一次詳細地址。",
)
ADDRESS_CONFIRMED_LINE = "已確認地址。"

NAME_CONTACT_QUESTION = "請問您姓名及聯繫方式？"
EMAIL_QUESTION = "請問您電子信箱？"
NEED_REPLY_QUESTION = "請問針對此次反應，需要回報後續嗎？"
REPLY_METHOD_QUESTION = "請問是要E-MAIL電子郵件還是電話回覆呢"
SUPPLEMENT_QUESTION = "最後，請問您還有沒有要補充的嗎？"
SUPPLEMENT_ACK = "好的，已為您紀錄"
CLOSING_LINE = "感謝您的來電，祝您順心平安，再見。"

RESULT = "complaint_recorded"

# 固定說法（xlsx 參考範圍）。選了清單以外的值就不記。
COMPLAINT_FIXED_ANSWERS: Dict[str, Tuple[str, ...]] = {
    "complaint_ongoing": ("不確定", "已停止", "仍在進行"),
    "complaint_violation": ("不確定", "燃放", "販賣", "儲存"),
    "cylinder_location": ("不確定", "車上", "店內", "店外"),
    "need_reply": ("是", "否"),
    "reply_method": ("電話", "電子郵件", "公文", "簡訊"),
}

# 檢舉投訴自己的欄位（只在主案類是檢舉投訴時寫入，切離時清空）。
# complaint_content、complaint_supplement 由流程照報案人原話記，不給 LLM 抽。
COMPLAINT_FIELDS = frozenset({
    "complaint_content",
    "complaint_ongoing",
    "complaint_violation",
    "cylinder_location",
    "complaint_place_name",
    "need_reply",
    "reply_method",
    "caller_email",
    "complaint_supplement",
})


def _compact(text: str) -> str:
    return "".join((text or "").split())


def has_complaint_keyword(text: str) -> Optional[str]:
    """報案人的話有沒有檢舉投訴的關鍵詞（前面是否定詞不算）。有就回傳那個詞。"""
    compact = _compact(text)
    for keyword in COMPLAINT_MAIN_KEYWORDS:
        start = compact.find(keyword)
        while start >= 0:
            if not _NEGATED.search(compact[:start]):
                return keyword
            start = compact.find(keyword, start + 1)
    return None


_SPOKEN_EMAIL_MAP = (
    ("小老鼠", "@"), ("老鼠", "@"), ("＠", "@"),
    ("點", "."), ("．", "."),
    ("零", "0"), ("一", "1"), ("二", "2"), ("三", "3"), ("四", "4"),
    ("五", "5"), ("六", "6"), ("七", "7"), ("八", "8"), ("九", "9"),
)
_EMAIL_RE = re.compile(r"[a-z0-9][a-z0-9._%+-]*@[a-z0-9-]+(?:\.[a-z0-9-]+)+")


def spoken_email(text: str) -> Optional[str]:
    """
    把唸出來的信箱轉成信箱格式。11/25 912 實測 LLM 兩次都拼錯
    （「AP638 小老鼠N T PC點點T W」記成 AP638NTPC@TW），改用規則：
    小老鼠→@、點→.、中文數字→阿拉伯數字，拿掉空白與字母之間的點（「A.K.」→AK），
    連續的點（STT 常重複「點點」）合成一個，全部轉小寫。轉不出合法格式就回傳 None。
    """
    s = text or ""
    # 英文唸法 at、dot 只認前後是空白的整個字，不然 kate、dotty 這種名字會被拆掉
    s = re.sub(r"(?i)(?<![a-z])at(?![a-z])", "@", s)
    s = re.sub(r"(?i)(?<![a-z])dot(?![a-z])", ".", s)
    if not any(k in s for k in ("小老鼠", "老鼠", "@", "＠")):
        return None
    # 「A.K.863」這種逐字母唸、STT 加了點的，先把「單一字母.」的點拿掉
    s = re.sub(r"(?<![A-Za-z])([A-Za-z])\.(?=[A-Za-z0-9 ])", r"\1", s)
    for spoken, char in _SPOKEN_EMAIL_MAP:
        s = s.replace(spoken, char)
    # 「。」是 STT 自己斷句加的標點，不是報案人唸的「點」（11/25 912 實測「T L L。Y A N」被拆成 tll.yan）
    s = re.sub(r"[^A-Za-z0-9@._%+-]", "", s).lower()
    # 「AT GMAIL小老鼠」這種 @ 講兩次的，只留第一個
    if s.count("@") > 1:
        head, _, tail = s.partition("@")
        s = head + "@" + tail.replace("@", "")
    s = re.sub(r"\.{2,}", ".", s).strip(".")
    s = s.replace(".@", "@").replace("@.", "@")
    found = _EMAIL_RE.search(s)
    if not found:
        return None
    # 「.COM 打 T W」這種 .tw 前的點沒聽到：.comtw → .com.tw（gov、edu、org、net 一樣）
    return re.sub(r"\.(com|gov|edu|org|net)tw$", r".\g<1>.tw", found.group(0))


def match_complaint_subcategory(text: str) -> Tuple[Optional[str], Optional[str]]:
    """從投訴項目的回答定次案類。回傳 (次案類, 命中的詞)；都沒有就 (None, None)。"""
    compact = _compact(text)
    if not compact:
        return None, None
    for sub, keywords in SUB_KEYWORDS:
        for keyword in keywords:
            if keyword in compact:
                return sub, keyword
    return None, None


def complaint_schema_and_rules() -> Tuple[Dict[str, str], str]:
    """檢舉投訴欄位的 JSON Schema 與抽取規則。只在主案類是檢舉投訴時送給 LLM。"""
    schema = {
        "complaint_ongoing": "不確定|已停止|仍在進行|null",
        "complaint_violation": "不確定|燃放|販賣|儲存|null",
        "cylinder_location": "不確定|車上|店內|店外|null",
        "complaint_place_name": "string|null",
        "need_reply": "是|否|null",
        "reply_method": "電話|電子郵件|公文|簡訊|null",
        "caller_email": "string|null",
    }
    rules = (
        "【檢舉投訴欄位】只依報案人本輪實際回答抽取；未提及 → null，不得從受理員問題複製答案。"
        "固定說法的欄位只能從列出的說法選一個，依意思判斷。\n"
        "- complaint_ongoing 持續狀態（爆竹煙火）：只能填 不確定、已停止、仍在進行。"
        "現在還在放、一直在放 → 仍在進行；放完了、停了、剛剛有放現在沒了 → 已停止；"
        "說不知道、不確定 → 不確定。沒講到 → null。\n"
        "- complaint_violation 違規行為（爆竹煙火）：只能填 不確定、燃放、販賣、儲存。"
        "有人在放 → 燃放；在賣、擺攤賣 → 販賣；囤放、堆放很多 → 儲存。沒講到 → null。\n"
        "- cylinder_location 鋼瓶位置（瓦斯鋼瓶）：只能填 不確定、車上、店內、店外。"
        "放在貨車、車子上 → 車上；放在店裡、屋內 → 店內；"
        "放在騎樓、人行道、防火巷、店門口、屋外 → 店外。沒講到 → null。\n"
        "- complaint_place_name 場所名稱：被投訴的店名、瓦斯行名稱、公司或大樓名稱，"
        "照報案人說的記；不是地址，地址不要填在這裡。沒講到 → null。\n"
        "- need_reply 需要回覆：只在受理員問要不要回報後續、或報案人主動說要你們回覆他時填。"
        "要、需要 → 是；不用、不需要 → 否。只講用電話或 E-MAIL 回覆也算 是。"
        "報案人只是留姓名、電話、信箱 → null。沒講到 → null。\n"
        "- reply_method 聯絡方式：是報案人要「用什麼方式回覆他」，只在講到回覆方式時填。"
        "電話回覆、打給我 → 電話；E-MAIL 回覆、寄信 → 電子郵件；公文 → 公文；簡訊 → 簡訊。"
        "報案人只是報上電話號碼或信箱（例如回答姓名及聯繫方式時說「電話0912…」）不算 → null。"
        "沒講到 → null。\n"
        "- caller_email 報案人電子信箱：照報案人講的記成信箱格式"
        "（「小老鼠」「at」→ @，「點」→ .，英文字母照講的拼）；說沒有、不提供 → null。"
    )
    return schema, rules
