"""
complaint_flow_119.py
━━━━━━━━━━━━━━━━━━━━
119 檢舉投訴題目與次案類關鍵詞。

沒有子模型。次案類用關鍵詞判定，未命中記「其它」。
問法跟火警、災害一樣：主動還不知道才問，條件要前置成立，被動不問。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from fire_tab_map_119 import MODE_ACTIVE, MODE_CONDITIONAL, MODE_PASSIVE

SUB_FIREWORK = "爆竹煙火"
SUB_LPG = "液化石油氣鋼瓶"
SUB_FIRE_SAFETY = "消防安全"
SUB_OTHER = "其它"
SUB_RESCUE = "救護"
SUB_DISCIPLINE = "服勤紀律"
SUB_HAZMAT = "危險物品"

STATUS_UNSURE = "不確定"
STATUS_STOPPED = "已停止"
STATUS_ONGOING = "仍在進行"
ACT_UNSURE = "不確定"
ACT_BURN = "燃放"
ACT_SELL = "販賣"
ACT_STORE = "儲存"
CYLINDER_UNSURE = "不確定"
CYLINDER_VEHICLE = "車上"
CYLINDER_INDOOR = "店內"
CYLINDER_OUTDOOR = "店外"
REPLY_YES = "是"
REPLY_NO = "否"
CHANNEL_PHONE = "電話"
CHANNEL_EMAIL = "電子郵件"
CHANNEL_DOC = "公文"
CHANNEL_SMS = "簡訊"

REASON_QUESTION = "請說明一下投訴的內容，我將幫您紀錄並錄案處理。"
NAME_QUESTION = "請問您姓名及聯繫方式？"
EMAIL_QUESTION = "請問您E-MAIL電子信箱？"
REPLY_QUESTION = "請問針對此次反應，需要回報後續嗎？"
CHANNEL_QUESTION = "請問是要E-MAIL電子郵件還是電話回覆呢？"
EXTRA_QUESTION = "最後，請問您還有沒有要補充的嗎？"
RECORDED_LINE = "好的，已為您紀錄"
CLOSING_LINE = "感謝您的來電，祝您順心平安，再見。"
RESCUE_TRANSFER_LINE = "這需要核對案件和人員。"
ADDRESS_CONFIRMED_LINE = "已確認地址。"
ADDRESS_QUESTIONS: Tuple[str, ...] = (
    "請給我明確地址",
    "地址在哪裡呢？附近有明顯建物或標示嗎？",
    "有路燈或電線桿嗎？給我路燈或電線桿上面的編號、大約靠近哪邊呢？",
)
RESULT_RECORDED = "complaint_recorded"

# 開場出現這些詞，且不是明確火警或救人，主類改成檢舉投訴。
# 「反應」單獨出現太寬，不放進來。「消防車」仍走火警。
COMPLAINT_ENTRY_KW: Tuple[str, ...] = ("陳情", "檢舉", "投訴", "抱怨")
COMPLAINT_BLOCK_FIRE_KW: Tuple[str, ...] = (
    "著火", "起火", "火災", "冒煙", "濃煙", "爆炸", "燒起來", "火燒車", "失火",
)
COMPLAINT_BLOCK_RESCUE_KW: Tuple[str, ...] = (
    "受傷", "流血", "出血", "昏倒", "昏迷", "暈倒",
    "沒呼吸", "沒有呼吸", "救護車", "叫救護", "救人",
)

# 次案類關鍵詞，順序就是優先順序。前者先判，避免瓦斯投訴被消防設備詞帶走。
# 不用單獨的「放」或「放了很多」：會掃到別的次案類。
_SUB_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (SUB_RESCUE, ("態度很差", "不幫我送醫", "救護人員", "消防人員", "EMT", "emt")),
    (SUB_LPG, ("桶裝瓦斯", "液化石油氣", "瓦斯桶", "鋼瓶")),
    (SUB_FIREWORK, ("爆竹煙火", "鞭炮", "爆竹", "煙火")),
)
_FIRE_SAFETY_EQUIPMENT: Tuple[str, ...] = (
    "滅火器", "消防栓", "室內栓", "撒水", "灑水", "泡沫", "警報器", "總機",
)
_FIRE_SAFETY_PROBLEM: Tuple[str, ...] = (
    "很爛", "有缺", "沒有設", "有問題", "不安全", "沒反應", "沒動作",
)

VENUE_SUBS = frozenset({SUB_FIRE_SAFETY, SUB_LPG, SUB_HAZMAT})
TIME_SUBS = frozenset({SUB_RESCUE, SUB_DISCIPLINE})

COMPLAINT_EXCLUSIVE_FIELDS = frozenset({
    "complaint_reason",
    "firework_status",
    "violation_act",
    "cylinder_location",
    "venue_name",
    "complaint_time",
    "need_reply",
    "reply_channel",
    "caller_email",
    "complaint_extra",
})
COMPLAINT_FIXED_ANSWERS: Dict[str, Tuple[str, ...]] = {
    "firework_status": (STATUS_UNSURE, STATUS_STOPPED, STATUS_ONGOING),
    "violation_act": (ACT_UNSURE, ACT_BURN, ACT_SELL, ACT_STORE),
    "cylinder_location": (CYLINDER_UNSURE, CYLINDER_VEHICLE, CYLINDER_INDOOR, CYLINDER_OUTDOOR),
    "need_reply": (REPLY_YES, REPLY_NO),
    "reply_channel": (CHANNEL_PHONE, CHANNEL_EMAIL, CHANNEL_DOC, CHANNEL_SMS),
}

# 歸一用的說法。較長的詞先比，避免「不需要」被「要」判成要回覆、「沒有在放」被「在放」判成仍在進行。
_NORMALIZE_KEYWORDS: Dict[str, Tuple[Tuple[str, Tuple[str, ...]], ...]] = {
    "firework_status": (
        (STATUS_STOPPED, ("沒有在放", "沒在放", "已經停", "不放了", "已停止", "停了", "結束")),
        (STATUS_ONGOING, ("仍在進行", "還在放", "正在放", "繼續放", "進行中", "還在")),
        (STATUS_UNSURE, ("不確定", "不知道", "不清楚")),
    ),
    "violation_act": (
        (ACT_SELL, ("販賣", "在賣", "賣煙火", "賣鞭炮", "賣爆竹")),
        (ACT_STORE, ("儲存", "存放", "囤積", "堆放")),
        (ACT_BURN, ("燃放", "放煙火", "放鞭炮", "放爆竹", "在放")),
        (ACT_UNSURE, ("不確定", "不知道", "不清楚")),
    ),
    "cylinder_location": (
        (CYLINDER_OUTDOOR, ("店外", "騎樓", "人行道", "防火巷", "店門口", "外面")),
        (CYLINDER_INDOOR, ("店內", "店裡", "店裏面", "店裡面", "室內")),
        (CYLINDER_VEHICLE, ("車上", "車內", "貨車", "車子")),
        (CYLINDER_UNSURE, ("不確定", "不知道", "不清楚")),
    ),
    "need_reply": (
        (REPLY_NO, ("不需要", "不用回", "不需", "不要", "不用", "沒有", "否")),
        (REPLY_YES, ("需要", "要回", "電子郵件", "是", "要", "好")),
    ),
    "reply_channel": (
        (CHANNEL_EMAIL, ("電子郵件", "電子信箱", "e-mail", "email", "信箱")),
        (CHANNEL_SMS, ("簡訊", "短信")),
        (CHANNEL_DOC, ("公文",)),
        (CHANNEL_PHONE, ("電話", "手機", "打給")),
    ),
}

_NO_EXTRA = frozenset({
    "沒有", "不用", "沒了", "無", "沒有了", "不用了",
    "沒補充", "沒有要補充", "不用補充", "沒有補充",
    "好", "嗯", "沒", "不用了謝謝", "沒有謝謝",
})
_REASON_FILLER = ("我要", "想要", "我想", "陳情", "檢舉", "投訴", "抱怨", "反應", "一下", "你們")


def _compact(text: str) -> str:
    return "".join((text or "").split())


@dataclass(frozen=True)
class ComplaintQuestion:
    element: str
    field: str
    mode: str
    stage: str
    question: str = ""
    condition: Optional[Callable[[Any], bool]] = None
    condition_text: str = ""


def _sub_is(*names: str) -> Callable[[Any], bool]:
    wanted = frozenset(names)

    def _match(case: Any) -> bool:
        return getattr(case, "sub_category", None) in wanted

    return _match


def _needs_reply(case: Any) -> bool:
    return getattr(case, "need_reply", None) == REPLY_YES


COMPLAINT_QUESTIONS: Tuple[ComplaintQuestion, ...] = (
    ComplaintQuestion(
        "事由", "complaint_reason", MODE_ACTIVE,
        "檢舉投訴-事由", REASON_QUESTION,
    ),
    ComplaintQuestion(
        "持續狀態", "firework_status", MODE_PASSIVE,
        "檢舉投訴-持續狀態", "現在還在放嗎？",
        _sub_is(SUB_FIREWORK), "次案類＝爆竹煙火",
    ),
    ComplaintQuestion(
        "違規行為", "violation_act", MODE_PASSIVE,
        "檢舉投訴-違規行為", "是有人在放煙火，還是在賣煙火？",
        _sub_is(SUB_FIREWORK), "次案類＝爆竹煙火",
    ),
    ComplaintQuestion(
        "鋼瓶位置", "cylinder_location", MODE_PASSIVE,
        "檢舉投訴-鋼瓶位置", "瓦斯桶是放在車上，還是店裡？",
        _sub_is(SUB_LPG), "次案類＝液化石油氣鋼瓶",
    ),
    ComplaintQuestion(
        "場所名稱", "venue_name", MODE_PASSIVE,
        "檢舉投訴-場所名稱", "那個地方叫什麼名字？",
        _sub_is(SUB_FIRE_SAFETY, SUB_LPG, SUB_HAZMAT),
        "次案類＝消防安全、液化石油氣鋼瓶、危險物品",
    ),
    ComplaintQuestion(
        "事發時間", "complaint_time", MODE_PASSIVE,
        "檢舉投訴-事發時間", "這件事是什麼時候發生的？",
        _sub_is(SUB_RESCUE, SUB_DISCIPLINE), "次案類＝救護、服勤紀律",
    ),
    ComplaintQuestion(
        "姓名及聯繫方式", "caller_name", MODE_ACTIVE,
        "檢舉投訴-報案人", NAME_QUESTION,
    ),
    ComplaintQuestion(
        "電子信箱", "caller_email", MODE_ACTIVE,
        "檢舉投訴-電子信箱", EMAIL_QUESTION,
    ),
    ComplaintQuestion(
        "需要回覆", "need_reply", MODE_ACTIVE,
        "檢舉投訴-需要回覆", REPLY_QUESTION,
    ),
    ComplaintQuestion(
        "聯絡方式", "reply_channel", MODE_CONDITIONAL,
        "檢舉投訴-聯絡方式", CHANNEL_QUESTION,
        _needs_reply, "需要回覆＝是",
    ),
    ComplaintQuestion(
        "補充", "complaint_extra", MODE_ACTIVE,
        "檢舉投訴-補充", EXTRA_QUESTION,
    ),
)


def classify_complaint_subcategory(text: str) -> Tuple[str, Optional[str]]:
    """
    依優先順序找次案類。

    回傳 (次案類, 命中的詞)。沒中時次案類是「其它」、詞是 None。
    """
    compact = _compact(text)
    folded = compact.lower()
    for sub, keywords in _SUB_KEYWORDS:
        for keyword in keywords:
            probe = keyword.lower() if keyword.isascii() else keyword
            haystack = folded if keyword.isascii() else compact
            if probe and probe in haystack:
                return sub, keyword
    if any(keyword in compact for keyword in _FIRE_SAFETY_EQUIPMENT):
        hit = next(keyword for keyword in _FIRE_SAFETY_EQUIPMENT if keyword in compact)
        return SUB_FIRE_SAFETY, hit
    if "設備" in compact and any(keyword in compact for keyword in _FIRE_SAFETY_PROBLEM):
        hit = next(keyword for keyword in _FIRE_SAFETY_PROBLEM if keyword in compact)
        return SUB_FIRE_SAFETY, f"設備{hit}"
    return SUB_OTHER, None


def normalize_complaint_value(field: str, text: Optional[str]) -> Optional[str]:
    """固定說法的欄位依意思歸一。對不上就回 None，不把原話塞進選項欄。"""
    groups = _NORMALIZE_KEYWORDS.get(field)
    if not groups:
        return None
    compact = _compact(text or "")
    if not compact:
        return None
    folded = compact.lower()
    best: Optional[str] = None
    best_len = -1
    for canonical, keywords in groups:
        for keyword in keywords:
            probe = keyword.lower()
            if probe in folded and len(probe) > best_len:
                best = canonical
                best_len = len(probe)
    return best


def reason_is_specific(text: Optional[str]) -> bool:
    """開場只說要投訴、沒講內容，事由還是要問。"""
    compact = _compact(text or "")
    if not compact:
        return False
    bare = compact
    for token in _REASON_FILLER:
        bare = bare.replace(token, "")
    return len(bare) >= 2


def is_no_extra(text: Optional[str]) -> bool:
    """補充那題答沒有、不用。"""
    compact = _compact(text or "")
    return compact in _NO_EXTRA


def email_from_answer(text: Optional[str]) -> Optional[str]:
    compact = _compact(text or "")
    if not compact or compact in _NO_EXTRA or compact in {"沒有信箱", "沒有email", "沒信箱"}:
        return None
    return (text or "").strip() or None


def complaint_fields_for(sub_category: Optional[str]) -> Tuple[str, ...]:
    """這個次案類要抽的欄位。主動、條件題每次都抽；被動題只在前置條件成立時抽。"""
    fields = [
        "complaint_reason", "caller_email", "need_reply", "reply_channel", "complaint_extra",
    ]
    if sub_category == SUB_FIREWORK:
        fields.extend(["firework_status", "violation_act"])
    if sub_category == SUB_LPG:
        fields.extend(["cylinder_location", "venue_name"])
    if sub_category in (SUB_FIRE_SAFETY, SUB_HAZMAT):
        fields.append("venue_name")
    if sub_category in TIME_SUBS:
        fields.append("complaint_time")
    return tuple(dict.fromkeys(fields))


def complaint_schema_and_rules(sub_category: Optional[str]) -> tuple[Dict[str, str], str]:
    """檢舉投訴欄位的 JSON Schema 與抽取規則。只在主類是檢舉投訴時送給 LLM。"""
    schema = {
        "complaint_reason": "string|null",
        "caller_email": "string|null",
        "need_reply": "是|否|null",
        "reply_channel": "電話|電子郵件|公文|簡訊|null",
        "complaint_extra": "string|null",
    }
    rules = (
        "【檢舉投訴欄位】只依報警人本輪實際回答抽取；未提及 → null，不得從受理員問題複製答案。\n"
        "- complaint_reason 事由：照報案人說的記下投訴內容。"
        "只說要投訴、檢舉、陳情、抱怨，沒講是什麼事 → null。\n"
        "- caller_email 電子信箱：報案人報出的 E-MAIL；沒有、不用 → null。\n"
        "- need_reply 需要回覆：只能填 是 或 否。"
        "要回報、要電話或信箱回覆 → 是；不要、不用、不需要 → 否。沒問到或沒表態 → null。\n"
        "- reply_channel 聯絡方式：只能填 電話、電子郵件、公文、簡訊。"
        "信箱、E-MAIL → 電子郵件；手機 → 電話。沒指定 → null。\n"
        "- complaint_extra 補充：最後問還有沒有要補充時，照報案人補充的話記；"
        "回答沒有、不用 → null。\n"
    )
    if sub_category == SUB_FIREWORK:
        schema["firework_status"] = "不確定|已停止|仍在進行|null"
        schema["violation_act"] = "不確定|燃放|販賣|儲存|null"
        rules += (
            "- firework_status 持續狀態：只能填 不確定、已停止、仍在進行。"
            "還在放 → 仍在進行；停了、沒在放 → 已停止；不知道 → 不確定。沒講到 → null。\n"
            "- violation_act 違規行為：只能填 不確定、燃放、販賣、儲存。"
            "有人在放 → 燃放；有人在賣 → 販賣；囤放、存放 → 儲存；不知道 → 不確定。沒講到 → null。\n"
        )
    if sub_category == SUB_LPG:
        schema["cylinder_location"] = "不確定|車上|店內|店外|null"
        schema["venue_name"] = "string|null"
        rules += (
            "- cylinder_location 鋼瓶位置：只能填 不確定、車上、店內、店外。"
            "騎樓、人行道、防火巷 → 店外；店裡 → 店內；不知道 → 不確定。沒講到 → null。\n"
            "- venue_name 場所名稱：照報案人說的店名或場所名記；沒講到 → null。\n"
        )
    if sub_category in (SUB_FIRE_SAFETY, SUB_HAZMAT):
        schema["venue_name"] = "string|null"
        rules += "- venue_name 場所名稱：照報案人說的店名或場所名記；沒講到 → null。\n"
    if sub_category in TIME_SUBS:
        schema["complaint_time"] = "string|null"
        rules += "- complaint_time 事發時間：照報案人說的時間記；沒講到 → null。\n"
    allowed = set(complaint_fields_for(sub_category))
    schema = {key: value for key, value in schema.items() if key in allowed}
    return schema, rules
