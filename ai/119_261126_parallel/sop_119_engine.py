"""
sop_119_engine.py
━━━━━━━━━━━━━━━━━
119 報案受理 — SOP 對話引擎

架構原則：
  - LLM 只負責抽取，腳本負責對話流程（絕不讓 LLM 決定下一句話）
  - DialogueIO 抽象隔離 I/O（支援 CLI / Streamlit Queue 橋接）
  - 每輪報案人輸入後：通用欄位嘗試抽取 + 案情摘要更新

使用方式（CLI 測試）::

    from sop_119_engine import SopEngine119, CliDialogueIO
    from llm_extractor_119 import LLMExtractor119
    from inference_pipeline import HierarchicalClassifier
    from classifier_with_llm import build_classifiers

    main_clf = HierarchicalClassifier()
    sub_clf  = build_classifiers()
    llm      = LLMExtractor119()

    engine = SopEngine119(
        io=CliDialogueIO(),
        main_classifier=main_clf,
        sub_classifiers=sub_clf,
        llm_extractor=llm,
    )
    engine.run()
    print(engine.case.to_dict())

使用方式（Streamlit Queue 橋接）::

    import queue, threading
    input_q  = queue.Queue()
    output_q = queue.Queue()
    io = QueueDialogueIO(input_q, output_q)
    engine = SopEngine119(io=io, ...)
    t = threading.Thread(target=engine.run, daemon=True)
    t.start()
"""

from __future__ import annotations

import os
import queue
import random
import re
import sys
import threading
import traceback
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from address_mapper_119 import get_location_mapper
from case_info_119 import CaseInfo119
from complaint_flow_119 import COMPLAINT_FIELDS, COMPLAINT_MAIN, has_complaint_keyword
from emergency_tab_map_119 import EMERGENCY_OWN_FIELDS, EMERGENCY_SHARED_FIELDS
from handlers import (
    SHARED_SEMANTIC_SLOTS,
    get_handler,
    parent_main_for_subcategory,
    sop_slots_for,
)
from important_tags_119 import important_case_level, match_important_tags, merge_important_tags
from llm_extractor_119 import LLMExtractor119, _get_group_pool, build_fallback_summary
from fuzzy_match_log_119 import (
    KIND_DISTRICT,
    KIND_LANDMARK,
    OUTCOME_CONFIRMED,
    OUTCOME_DENIED,
    OUTCOME_UNCONFIRMED,
    record_fuzzy_match,
)
from address_hint_119 import (
    ASK_DISTRICT,
    LandmarkMatch,
    is_uncertain_answer,
    normalized_address_from_hint,
    phonetic_correction_note,
    parse_landmark_hint,
    ASK_FLOOR,
    ASK_NUMBER,
    ASK_ROAD,
    GENERIC_ADDRESS_RETRY,
    LANDMARK_NOT_FOUND_RETRY,
    POLE_ASK_DOOR,
    STREETLIGHT_ASK_NUMBER,
    STREETLIGHT_RECHECK,
    GUIDED_OPENING,
    build_hint_question,
    floor_suppress_reason,
    parse_address_hint,
)
from location_validation_119 import (
    addrcheck_failure_reason,
    load_landmark_names,
    load_mrt_location_names,
    query_jurisdiction,
    verify_address_detail,
    verify_address_status,
    lookup_landmark_table,
    mrt_query_candidates,
)
from landmark_unresolved_log_119 import REASON_DENIED, REASON_NOT_FOUND, record_unresolved
import timing_119
from sop_utils_119 import (
    extract_streetlight_or_pole,
    extract_streetlight_number_only,
    HIGHWAY_DIRECTION_RE,
    highway_addrcheck_query,
    address_ask_should_include_floor,
    build_address_ask_questions,
    dropped_address_details,
    is_bare_district_or_city,
    landmark_layer_from_hint,
    build_highway_address,
    build_intersection_address,
    build_street_address,
    classify_location_type,
    clean_address_fragment,
    compose_street_address,
    extract_address_hint,
    extract_address_district,
    extract_address_number,
    extract_address_road,
    extract_highway_components,
    extract_intersection_roads,
    extract_alley_only,
    extract_lane_alley,
    extract_road_section,
    extract_street_address_components,
    has_complete_street_address,
    is_house_number_only,
    is_street_address,
    is_usable_address,
    validate_phone_number,
    extract_patient_info_hint,
    extract_pregnancy_info_hint,
    extract_vital_signs_hint,
    looks_like_address_response,
    looks_like_pregnancy_count,
    merge_address,
    parse_vital_slot,
    parse_yes_no,
    parse_yes_no_for_question,
    road_has_alley,
    road_has_lane,
    road_has_section,
    strip_district_prefix_from_road,
)
from hard_subcategory_rules_119 import match_hard_subcategory, match_named_heritage
from incoming_caller_119 import classify_incoming_line, fetch_incoming_caller
from report_case_119 import find_listed_unit_code, lookup_report_case, unit_code_as_listed
from subcategory_keywords_119 import match_rescue_subcategory


# ─── DialogueIO 抽象 ──────────────────────────────────────────────────────────

class DialogueIO(ABC):
    """I/O 抽象層：統一 say() / hear_text() 介面。"""

    @abstractmethod
    def say(self, text: str) -> None:
        """輸出一句話給使用者（不等待回應）。"""

    @abstractmethod
    def hear_text(self) -> str:
        """等待並讀取使用者的輸入文字。"""

    def ask(self, question: str) -> str:
        """say(question) + hear_text() 的組合。"""
        self.say(question)
        return self.hear_text()


class CliDialogueIO(DialogueIO):
    """CLI 除錯用 I/O：say→print，hear_text→stdin。"""

    def say(self, text: str) -> None:
        print(f"\n【系統】{text}", flush=True)

    def hear_text(self) -> str:
        try:
            return input("【報案人】").strip()
        except EOFError:
            return ""


class QueueDialogueIO(DialogueIO):
    """
    Streamlit 執行緒橋接 I/O。

    output_q 事件格式
    -----------------
    {"type": "chat",           "role": "assistant"|"caller", "text": "..."}
    {"type": "case_update",    "case": {...}}
    {"type": "classification", "main": ..., "main_conf": ...,
                               "sub": ...,  "sub_conf": ...}
    {"type": "stage_update",   "stage": "..."}
    {"type": "stopped",        "result": "dispatched"|"ohca_transfer"|
                                         "human_transfer"|"error"|"manual_end"}
    {"type": "error",          "message": "..."}
    """

    def __init__(
        self,
        input_q:  "queue.Queue[str]",
        output_q: "queue.Queue[Dict[str, Any]]",
    ):
        self._input_q  = input_q
        self._output_q = output_q

    def say(self, text: str) -> None:
        self._output_q.put({"type": "chat", "role": "assistant", "text": text})

    def hear_text(self) -> str:
        """等待報案人輸入（caller 訊息由 Streamlit UI 自行顯示，避免重複）。"""
        return self._input_q.get()

    def emit(self, event: Dict[str, Any]) -> None:
        """直接推送任意事件（非對話類事件）。"""
        self._output_q.put(event)


# ─── 流程控制訊號 / 例外 ──────────────────────────────────────────────────────

# UI 主動結束時寫入 input_q 的哨兵值（不會當成報案人原話入 transcript）
END_FLOW_SENTINEL = "__END_FLOW__"

_RESCUE_SLOT_MEANINGS: Dict[str, str] = {
    "incident_description": "現場發生什麼事",
    "consciousness": "是否有意識",
    "breathing": "呼吸",
    "patient_count": "患者人數",
    "patient_gender": "患者性別",
    "patient_age": "患者年齡",
    "current_condition": "目前狀況（依子類語義：傷情/現場安全/酒精/炭盆/繩子等）",
    "medical_history": "病史或現場陪同（依子類語義）",
    "collapse_cause": "路倒原因",
    "injury_cause": "受傷原因/機制",
    "injury_location": "受傷部位",
    "injury_severity": "傷勢",
    "injury_place": "發生場所",
    "crash_vehicles": "事故車種",
    "crash_trapped": "人員受困",
    "conflict_status": "衝突狀況",
    "weapon_held": "持械",
    "tocc": "TOCC 旅遊職業接觸群聚史",
    "ingested_substance": "服用藥物",
    "pregnancy_week": "懷孕週數",
    "due_date": "預產期",
    "multiple_pregnancy": "胎次與胎數",
    "water_broken_bleeding": "破水或出血",
    "contractions": "陣痛狀況",
    "prenatal_history": "產檢狀況",
    "prenatal_clinic": "產檢醫院",
    "consciousness_level": "意識",
    "caller_relation": "報案身分",
    "caller_location": "報案人位置",
    "drinking_status": "是否飲酒",
    "collapse_status": "路倒狀況",
    "patient_appearance": "外觀特徵",
    "companion_present": "身旁親友",
    "mobility": "平常行動能力",
    "symptom_onset": "症狀發生時間",
    "scene_access": "現場進入條件",
    "charcoal_status": "炭盆狀況",
    "patient_location": "患者位置（燒炭）",
    "fall_status": "墜落狀況",
    "fall_height": "墜落高度",
    "fall_position": "患者位置（墜落傷）",
    "stuck_location": "卡住位置",
    "hanging_status": "上吊狀況",
    "break_in_need": "破門需求",
    "hanging_location": "患者位置（上吊）",
    "cutting_tool": "工具",
    "tool_status": "工具移除",
    "drug_amount": "藥物數量",
    "medicine_bag": "藥袋",
    "aggression": "攻擊傾向",
    "injured_count": "受傷人數",
    "forced_admission": "強制送醫",
    "forced_admission_reason": "強制送醫原因",
    "family_accompany": "家屬陪同",
    "electric_type": "電擊種類",
    "power_off": "現場是否已斷電",
    "patient_identity": "傷患身分",
    "drowning_status": "溺水狀況",
    "symptoms": "病徵",
    "chief_complaint": "主訴",
    "burn_cause": "燒燙傷原因",
    "burn_severity": "燙傷傷勢",
    "drowning_cause": "溺水原因",
    "pesticide_type": "農藥種類",
    "pesticide_amount": "農藥劑量",
}


# ─── 救護、緊急救援次案類判定：信心度追問門檻值 ──────────────────────────────────
# 於 _accepted_emergency_sub()、_settle_emergency_subcategory()、_ems_sub_settled() 使用。
#   CONF   : top-1 信心值低於此值 → 追問（模型本身沒把握）
#   MARGIN : top1−top2 機率差低於此值 → 追問（前兩名咬得很近、兩類難分）
#   MAX_REASK : 最多追問次數
SUB_CONF_THRESHOLD: float = 0.7
# 緊急救援 v2 是 8 類。整段通話送進去時，最高信心常常只有 0.4～0.66，
# 但和第一名的差距仍大於 0.2。沿用救護的 0.7 會讓這個模型永遠寫不進次案類。
EMERGENCY_BERT_CONF_THRESHOLD: float = 0.35
SUB_MARGIN_THRESHOLD: float = 0.15
MAX_SUB_REASK: int = 2

# 救護判不出次案類時依序追問的兩句（使用者 11/06 決定），兩句問完還判不出來就轉真人
EMS_SUB_REASK_QUESTIONS = (
    "請問發生什麼事呢？",
    "請再說明一次發生什麼事情需要救護車呢？",
)


def _ems_sub_settled(sub: Optional[str], conf: Optional[float], source: Optional[str],
                     margin: Optional[float]) -> bool:
    """救護次案類算不算判出來：硬規則、救護關鍵字命中就算；
    分類模型要信心夠高、第一名跟第二名差得夠多才算（跟緊急救援同一個標準）。"""
    if not sub:
        return False
    if source in ("hard_rule", "keyword"):
        return True
    return (conf is not None and conf >= SUB_CONF_THRESHOLD
            and (margin is None or margin >= SUB_MARGIN_THRESHOLD))

# ─── 火警次案類：margin 閘門 ─────────────────────────────────────────────────────
# 火警不走「追問發生什麼事」，而是每輪自動重跑分類。除了既有的
# FIRE_BERT_CONF_THRESHOLD(=0.5) 信心值門檻，再加 top1−top2 margin 門檻：
# 前兩名咬得太近（兩類難分）時不填入/不切換，等文字更清楚的下一輪再說。
FIRE_SUB_MARGIN_THRESHOLD: float = 0.15

# ─── 主分類（火警/救護/…）：信心與 margin 追問 ────────────────────────────────
# 主類別模稜兩可（信心低或前兩名接近）→ 追問釐清，避免一開始就走錯整條 SOP。
MAIN_CONF_THRESHOLD: float = 0.7
MAIN_MARGIN_THRESHOLD: float = 0.15
MAX_MAIN_REASK: int = 1

# ─── 其他案類：E1 安全網 / E2 轉出前釐清 ──────────────────────────────────────
# BERT 會把明確救護案（吞藥自殺、鬥毆傷…）誤送「其他案類」而靜默轉人工、不跑 SOP。
#   E1：命中「明確救護」高貼合關鍵詞 → 直接改派救護（治安模糊的打架除外）。
#   E2：其他案類轉出前追問一次，依『答案』（不重跑主 BERT）改派救護/火警/緊急救援。
# E1 不強制轉救護、改交 E2 追問的「治安模糊」子類：
AMBIGUOUS_RESCUE_SUBCATS: Tuple[str, ...] = ("打架受傷",)
# 明確自傷類：taxonomy 屬救護，但 BERT 常把「有人上吊」等誤送緊急救援（見 9/10 上吊×2）。
# 分類階段：自傷類一律先走救護（上吊即使需破門，也是先進救護上吊流程，之後才於流程中
# 轉緊急救援——那是下游 mid-flow 轉換，不在此分類判斷）。
SELF_HARM_RESCUE_SUBCATS: Tuple[str, ...] = ("上吊", "割腕", "燒炭", "吞食藥物")
# 墜落傷判定規則（受理員實務，使用者告知）：墜落預設走救護「墜落傷」；唯當事人被卡住/
# 夾住/在一般人到不了處才「於分類階段」即算緊急救援。命中時 E1 不把墜落搶回救護。
FALL_TRAP_KW: Tuple[str, ...] = (
    "受困", "困住", "卡住", "卡在", "夾住", "夾在", "被壓", "壓住", "壓在",
    "搆不到", "構不到", "搆不著", "拉不上來", "上不來", "下不去", "動彈不得",
    "山谷", "懸崖", "峭壁", "深井", "水溝", "邊坡", "到不了", "無法到達",
)
# 需破門/進不去的訊號：上吊等自傷案「流程中」發現需消防破門（如當事人反鎖在家）→
# 改判緊急救援、加派消防車（使用者告知的實務規則）。用否定感知避免「沒有反鎖/進得去」。
BREAK_IN_KW: Tuple[str, ...] = (
    "破門", "要破門", "需要破門", "撞門", "門反鎖", "反鎖", "門鎖住", "鎖住",
    "門打不開", "打不開", "進不去", "進不了", "門開不了", "打不開門", "鎖在裡面",
    "鎖在家", "鎖在屋", "反鎖在",
)
# E2 追問答案的路由關鍵詞（火警/緊急救援用強詞，避免『沒有火』之類反被誤命中）：
OTHER_CLARIFY_INJURY_KW: Tuple[str, ...] = (
    "受傷", "有傷", "流血", "出血", "被打", "打傷", "被砍", "被刺", "刺傷",
    "昏", "暈", "倒地", "沒反應", "沒有反應", "沒呼吸", "沒有呼吸",
    "不舒服", "不適", "很痛", "中毒", "救護車", "叫救護", "沒意識", "沒有意識",
)
OTHER_CLARIFY_FIRE_KW: Tuple[str, ...] = (
    "著火", "起火", "火災", "火警", "冒煙", "濃煙", "爆炸", "燒起來",
    "火燒車", "失火",
)
OTHER_CLARIFY_EMERGENCY_KW: Tuple[str, ...] = (
    "受困", "困住", "電梯", "跳樓", "墜樓", "被壓", "壓住", "瓦斯外洩", "瓦斯漏氣",
)


# 轉接真人時對報案人講的話，整個系統統一這一句（11/06 使用者決定）。見 SopEngine119._transfer_to_human。
TRANSFER_LINE = "請不要掛斷電話，我馬上幫您轉接專人。"


class TransferToHumanError(Exception):
    """觸發時立即中止 handler 並轉接真人接線員。"""

    def __init__(self, reason: str = "transfer", *, result: str = "human_transfer"):
        super().__init__(reason)
        self.reason = reason
        # result: "ohca_transfer" | "human_transfer"
        self.result = result


class FlowAbortedError(Exception):
    """操作員主動結束流程時拋出，優雅中止 SOP。"""


class SubCategorySwitched(Exception):
    """子類/垂片在對話中途切換，需中斷當前 handler 並重入新流程。"""

    def __init__(self, old: Optional[str], new: str):
        super().__init__(f"{old} -> {new}")
        self.old = old
        self.new = new


class MainCategorySwitched(Exception):
    """進細類前主類改變，需中斷當前大類並重入新流程。"""

    def __init__(self, old: Optional[str], new: str):
        super().__init__(f"{old} -> {new}")
        self.old = old
        self.new = new


_SWITCHABLE_MAIN_CATS = frozenset({"救護", "火警", "緊急救援", "災害"})

_DISPATCH_LINE_BY_MAIN = {
    "火警": "已確認地址，消防車已派出了喔。",
    "緊急救援": "已確認地址，救援人員已派出了喔。",
    "救護": "已確認地址，救護車已派出了喔。",
}

# 切大類時清空的專屬欄。同名共用欄（地址、incident_description、聯繫方式）不在此列。
RESCUE_EXCLUSIVE_FIELDS = frozenset({
    "consciousness",
    "breathing",
    "is_ohca",
    "patient_count",
    "patient_gender",
    "patient_age",
    "caller_is_patient",
    "current_condition",
    "medical_history",
    "collapse_cause",
    "injury_cause",
    "injury_location",
    "injury_severity",
    "injury_place",
    "crash_vehicles",
    "crash_trapped",
    "conflict_status",
    "weapon_held",
    "tocc",
    "ingested_substance",
    "blood_glucose",
    "blood_pressure",
    "seizure_info",
    "pregnancy_week",
    "due_date",
    "multiple_pregnancy",
    "water_broken_bleeding",
    "contractions",
    "prenatal_history",
    "prenatal_clinic",
    # 以下是救護照 OK 表新增的欄位（各次案類 handler 在問）
    "consciousness_level",
    "caller_relation",
    "caller_location",
    "drinking_status",
    "collapse_status",
    "patient_appearance",
    "companion_present",
    "mobility",
    "symptom_onset",
    "scene_access",
    "charcoal_status",
    "patient_location",
    "fall_status",
    "fall_height",
    "fall_position",
    "stuck_location",
    "hanging_status",
    "break_in_need",
    "hanging_location",
    "cutting_tool",
    "tool_status",
    "drug_amount",
    "medicine_bag",
    "aggression",
    "injured_count",
    "forced_admission",
    "forced_admission_reason",
    "family_accompany",
    "electric_type",
    "power_off",
    "patient_identity",
    "drowning_status",
    "symptoms",
    "chief_complaint",
    "burn_cause",
    "burn_severity",
    "drowning_cause",
    "pesticide_type",
    "pesticide_amount",
})
FIRE_EXCLUSIVE_FIELDS = frozenset({
    "fire_or_smoke",
    "smoke_color",
    "burning_object",
    "fire_trend",
    "fire_category",
    "fire_level",
    "fire_tab",
    "fire_incident_type",
    "caller_position",
    "caller_role",
    "people_trapped",
    "trapped_count",
    "building_total_floors",
    "fire_floor",
    "fire_spread",
    "building_layout",
    "factory_scale_type",
    "factory_people_present",
    "hazardous_materials",
    "vehicle_type",
    "vehicle_count",
    "vehicle_occupants",
    "vehicle_occupant_count",
    "road_type",
    "outdoor_fire_type",
    "nearby_water_source",
    "affected_targets",
    "building_type_code",
    "has_flame",
    "smoke_color_code",
    "has_explosion",
    "spread_risk",
    "people_trapped_code",
    "building_floors_code",
    "fire_floor_code",
    "building_structure",
    "burn_area_code",
    "access_water_info",
    "non_building_fire",
    "vehicle_wildfire_code",
    "minor_fire_code",
    "place_usage",
    "trapped_status",
    "door_response",
    "building_construction",
    "odor",
    "explosion_status",
    "fire_origin_part",
    "engine_off_status",
    "injury_status",
    "cargo",
    "extinguish_status",
    "vehicle_motion",
    "plate_number",
    "alarm_status",
    "source_located",
    "target_object",
    # 各垂片共用的是否延燒、燃燒面積（1106 xlsx）
    "spread_reached",
    "burning_area",
    "power_outage",
    # 以下是火警照 1013 xlsx 新增的欄位（火警垂片在問）
    "building_type",
    "factory_type",
    "vehicle_kind",
    "vehicle_model",
    "vehicle_power",
    "vehicle_power_motorcycle",
    "bicycle_type",
})
# 災害通用流程自己的欄位。切離災害時清空。
DISASTER_EXCLUSIVE_FIELDS = frozenset({
    "disaster_injury",
    "disaster_trapped_count",
    "traffic_impact",
})
# 災害跟別的垂片名稱一字不差、共用的欄位：人員受困、火煙狀況（火警）、報案人位置、報案身分（救護）。
# 主類是災害時也可以寫入；切大類時新大類也用到就保留，用不到就清空。
DISASTER_SHARED_FIELDS = frozenset({
    "trapped_status",
    "fire_or_smoke",
    "caller_location",
    "caller_relation",
})
# 緊急救援題目表（1106 xlsx）自己的欄位。切離緊急救援時清空。
# 跟救護、火警、災害共用的欄位見 EMERGENCY_SHARED_FIELDS（emergency_tab_map_119）：
# 主類是緊急救援時也可以寫入；切大類時新大類也用到就保留，用不到就清空。
EMERGENCY_EXCLUSIVE_FIELDS = EMERGENCY_OWN_FIELDS


# ─── SOP 引擎 ─────────────────────────────────────────────────────────────────

# addrCheck 明確否決過的候選不得復活。最終挑選只比「哪個字多」，
# 而 LLM 整合出來的地址往往最長，被 API 否決後仍會在最後被撿回來。
# api_status 為 None 是「還沒驗過」，仍可復活（09-02 那通就是這種）。
_API_REJECTED_REASONS = frozenset(
    {"not_found", "road_only", "ambiguous", "invalid_format"}
)


class SopEngine119:
    """
    119 SOP 主引擎。

    參數
    ----
    io : DialogueIO
        I/O 實作（CLI / Queue）
    main_classifier : HierarchicalClassifier | None
        主分類器（None 時跳過分類，需在外部預設 case.main_category）
    sub_classifiers : _ClassifierRegistry | None
        子分類器 registry（None 時跳過子分類）
    llm_extractor : LLMExtractor119 | None
        LLM 抽取器（None 時跳過所有 LLM 步驟）
    debug : bool
        是否印出 LLM 輸入/輸出
    """

    def __init__(
        self,
        io: DialogueIO,
        main_classifier=None,
        sub_classifiers=None,
        llm_extractor: Optional[LLMExtractor119] = None,
        debug: bool = False,
    ):
        self._io          = io
        self._main_clf    = main_classifier
        self._sub_clf     = sub_classifiers
        self._llm         = llm_extractor
        self._debug       = debug
        self.case         = CaseInfo119()
        self._case_lock   = threading.Lock()
        self._extracted_caller_count = 0
        self._bridged     = False
        # 受理員手動指定過案類：之後不再自動改判主／次案類（2026-12-01）
        self._manual_category = False
        self._sub_reclassify_enabled = False
        self._main_reclassify_enabled = False
        # C：意識異常情境下的「是否服藥/中毒」探問整通只問一次
        self._cause_ingestion_probed = False
        # 地址流程跑完即上鎖，之後不再讓地標/捷運/路口關鍵字覆寫已成立的地點
        self._address_locked = False
        # 問地址、重問地址期間為真；這輪報案人回復不進分類器拼接。
        self._asking_address = False
        # 地址提問結束時的報案人輪數。摘要要等比這更新的一輪才進模型。
        self._address_done_caller_count: Optional[int] = None
        # 有沒有對報案人說過「車已派出」，讓派車那句整通只講一次（見 _announce_dispatch）。
        # 2026-09-06 04:46 實測，申訴案沒問到地址、沒派任何車，卻對報案人說「救護車已派出」，
        # 所以其他句子（轉人工、問姓名電話）都不再提派車，只有 _announce_dispatch 會講。
        self._dispatch_announced = False
        self._dropped_details_asked = False
        self._probed_result = None
        # B：同一通內已被報案人否決過的模糊地標（matched/resolved），不再重複提案。
        self._denied_landmarks: set = set()
        # addrCheck 用猜的找到的地標（報案人講的話, 比對結果, hint, 型態），覆誦時報案人否認要丟掉
        self._landmark_guess: Optional[tuple] = None
        # 對照地址對應的名稱（地標表的名稱、addrCheck 找到的地標），覆誦時判斷對照地址是不是只有「區＋名稱」
        self._reference_name: Optional[str] = None
        # 報案人只給得出電線桿（或路燈編號查不到）、沒有門牌時記下報案人的講法，地址失敗時改用這個標記方式
        self._pole_address: Optional[str] = None
        # 報案人提到路燈但還沒講編號：接下來只講數字就當路燈編號，地址流程也改問編號
        self._awaiting_streetlight_number = False
        # 地點驗證失敗、要請報案人重講時用的問句；沒設就用 GENERIC_ADDRESS_RETRY
        self._retry_question: Optional[str] = None
        # 行政區若是臺語音近「猜」出來的，記 (原片段, 猜測值)，
        # 必須讓報案人覆誦確認；未確認前不得當成已知地址交給派遣或真人。
        self._district_guess: Optional[tuple] = None
        self._district_guess_score: Optional[float] = None
        # 同一次猜測只取樣一次，否則「否認 → 還原」會重複計數、污染統計。
        self._district_guess_sampled = False
        # 街路映射表預設不套用，查無才開啟
        # 街路映射表（map_street.json）的套用時機：
        #   defer（預設）先拿報案人原話問 addrCheck，查無才套表並自動重查
        #   eager        沿用舊行為，驗證前就先套表
        # 查無時是「套表 → 自動重查 API」，不會多問報案人。226 通離線重放
        # 顯示 defer 的提問平均由 4.30 降到 4.07（變少 53 通、變多 8 通）。
        # 若 STT 品質明顯變差、defer 反而拖長通話，設 STREET_MAPPING_MODE=eager
        # 即可切回舊行為，不必改程式。
        self._street_mapping_enabled = (
            os.getenv("STREET_MAPPING_MODE", "defer").strip().lower() == "eager"
        )
        # 最後一次 addrCheck hint 的解析結果，供引導式判斷哪些元件已獲確認
        self._last_hint_advice = None
        # 地址候選累積：重問不清空，失敗時整包交給受理員。
        # 每筆 {"text","source","turn","api_status","api_hint"}
        self._address_candidates: List[Dict[str, Any]] = []
        # 地址流程的總提問預算。五步流程各階段都會問，不設總上限的話
        # 最壞情況會問二十幾次——急案不能這樣拖。用完就直接進第五步。
        self._address_asks_used = 0
        # 來電號碼預填：unknown 不寫地址；mobile 只填區；landline 填完整地址並先核對。
        self._incoming_line_type = "unknown"
        self._incoming_address_pending = False
        self._incoming_address_accepted = False
        self._mobile_district_prefill = False
        # 回報對上案類之後，抽取改走該案類的父類與 SOP 槽位。對上前維持 None。
        self._report_parent_category: Optional[str] = None
        self._report_allowed_fields: Optional[frozenset] = None
        # 這通電話的通話編號（apiserver 開 session 時帶入），寫地址驗證紀錄到資料庫時對回 cases.uuid
        self._call_uuid: Optional[str] = None
        # 本輪可與欄位分組同時送出的 LLM。只放輸入在送出前就固定的請求。
        self._confirm_llm_context: Optional[Dict[str, Any]] = None
        self._prefetch_address_false = None
        self._prefetch_address_false_text: Optional[str] = None
        self._prefetch_address_true = None
        self._prefetch_address_true_text: Optional[str] = None
        self._prefetch_confirmation = None
        self._prefetch_confirmation_key: Optional[Tuple[str, str, str]] = None

    # ── 工具方法 ──────────────────────────────────────────────────────────────

    def _say(self, text: str) -> None:
        if self._bridged:
            return
        self._io.say(text)
        with self._case_lock:
            self.case.transcript.append({"role": "assistant", "text": text})

    def _hear(self) -> str:
        text = self._io.hear_text()
        if text == END_FLOW_SENTINEL:
            raise FlowAbortedError("manual end requested")
        turn = {"role": "caller", "text": text}
        if self._asking_address:
            turn["skip_classifier"] = True
        with self._case_lock:
            self.case.transcript.append(turn)
        return text

    def _get_last_assistant_question(self) -> Optional[str]:
        """從 transcript 取本輪對應的受理員問句（跳過最後一則報案人回答）。"""
        transcript = self.case.transcript or []
        if len(transcript) < 2:
            return None
        # transcript[-1] 為當前報案人回答，向前找最近受理員問句
        for turn in reversed(transcript[:-1]):
            if turn.get("role") == "assistant":
                q = (turn.get("text") or "").strip()
                if q:
                    return q
        return None

    def _iter_caller_qa_pairs(self) -> List[tuple]:
        """從 transcript 產生 (受理員問題, 報案人回答) 序列。"""
        pairs: List[tuple] = []
        last_q: Optional[str] = None
        for turn in self.case.transcript:
            role = turn.get("role")
            text = (turn.get("text") or "").strip()
            if role in ("assistant", "agent") and text:
                last_q = text
            elif role == "caller" and text:
                pairs.append((last_q, text))
        return pairs

    def _is_field_filled(self, field: str) -> bool:
        with self._case_lock:
            return self.case.is_field_filled(field)

    def _ensure_known_fields_from_history(self) -> None:
        """
        從尚未處理的歷史報案人輸入中補抽各欄位。
        每一則報案人回答都以 LLM 跨欄位抽取為準（與 _after_caller_input 一致）。
        """
        pairs = self._iter_caller_qa_pairs()
        if self._extracted_caller_count >= len(pairs):
            return

        new_pairs = pairs[self._extracted_caller_count:]
        for question, caller_text in new_pairs:
            if not caller_text:
                continue
            self._extract_all_fields_from_reply(caller_text, question=question)

        self._extracted_caller_count = len(pairs)
        self._notify_case_update()
        if self.case.main_category == "火警":
            self._refresh_fire_subtype_from_bert()
        self._sync_patient_context()

    def _sync_patient_context(self) -> None:
        """
        從通話歷史以規則補強患者語境（性別稱謂、報案人是否即患者）。
        僅在對應欄位尚未填入時寫入。
        """
        from sop_utils_119 import (
            infer_caller_is_patient,
            infer_patient_gender_from_honorific,
        )

        parts = [self.case.full_caller_text()]
        if self.case.incident_description:
            parts.append(self.case.incident_description)
        full_text = "\n".join(p for p in parts if p)

        # 救護、緊急救援照 xlsx 垂片：性別記「男性／女性」；報案人是不是患者記在「報案身分」，
        # 由模型照規則抽，不另外判廠商的「報案人是否即患者」（救護 11/02、緊急救援 11/06 使用者決定）
        xlsx_fields = self._fields_category() in ("救護", "緊急救援")
        with self._case_lock:
            if not self.case.patient_gender and full_text:
                gender = infer_patient_gender_from_honorific(full_text)
                if gender and xlsx_fields:
                    gender = {"男": "男性", "女": "女性"}.get(gender, gender)
                if gender:
                    self.case.patient_gender = gender

            if not xlsx_fields and self.case.caller_is_patient is None and full_text:
                is_patient = infer_caller_is_patient(full_text)
                if is_patient is not None:
                    self.case.caller_is_patient = is_patient

        self._notify_case_update()

    def _transfer_to_human(self, reason: str) -> None:
        """
        轉接真人。各垂片在 xlsx 規定要轉真人的條件成立時呼叫，條件本身寫在各垂片。
        1. 已經轉接過就什麼都不做：轉接後真人接手，系統還在旁邊聽、照樣抽欄位，
           條件可能再成立一次，這時不能再講話或再轉，否則會打斷真人的通話。
        2. 講統一的那句話（TRANSFER_LINE），同時記進對話紀錄。
        3. 丟出 TransferToHumanError，立刻停下目前在問的題目，交給報案流程最外層收尾：
           標記已轉接、流程階段與結果記成「human_transfer」、通知前端 AI 不再問問題。
           通話不會結束；下游看到結果是 human_transfer 會跳轉接提示、不掛電話。
        reason 只記在 log，方便事後查是哪個條件觸發的，不會講給報案人聽。
        """
        if self._bridged:
            return
        self._debug_print("transfer_to_human", reason)
        self._say(TRANSFER_LINE)
        raise TransferToHumanError(reason, result="human_transfer")

    def _announce_dispatch(self, line: str) -> None:
        """
        告訴報案人車已派出。承辦的受理順序：主案類、次案類都確定了才講派車，
        所以各有流程的大類在自己確定次案類的地方呼叫（救護：次案類判斷完；
        火警：案類分析完；緊急救援：次案類追問結束之後；
        災害：地址確認後跑一次子類辨識，辨不出來也講，因為題目不靠子類才能開始）。
        - 整通只講一次：中途換次案類、換垂片再呼叫也不會重講
        - 地址沒確認成功就不講：跟改之前一樣，地址失敗時不對報案人說車已派出
        """
        if self._dispatch_announced or not self.case.address_confirmed:
            return
        self._say(line)
        self._dispatch_announced = True

    def _ask(self, question: str) -> str:
        self._say(question)
        return self._hear()

    def _ask_and_extract(self, question: str) -> str:
        """詢問並以「本輪問題 + 報案人回答」觸發 LLM 跨欄位抽取。"""
        answer = self._ask(question)
        self._after_caller_input(answer, question=question)
        return answer

    def _ask_address_and_extract(self, question: str) -> str:
        """問地址或重問地址。這輪報案人回復不進分類器拼接。"""
        self._asking_address = True
        try:
            return self._ask_and_extract(question)
        finally:
            self._asking_address = False

    def _emit(self, event: Dict[str, Any]) -> None:
        if isinstance(self._io, QueueDialogueIO):
            self._io.emit(event)

    def _emit_classification(
        self,
        *,
        main: Optional[str],
        main_conf: Optional[float],
        sub: Optional[str],
        sub_conf: Optional[float],
        sub_source: Optional[str] = None,
    ) -> None:
        """分類事件一律帶上疑似次案類，避免後一則事件把前端提醒清掉。"""
        self._emit({
            "type": "classification",
            "main": main,
            "main_conf": main_conf,
            "sub": sub,
            "sub_conf": sub_conf,
            "sub_source": sub_source,
            "suspected_sub_category": self.case.suspected_sub_category,
        })

    def _notify_case_update(self) -> None:
        self._emit({"type": "case_update", "case": self.case.to_dict()})

    def _set_stage(self, stage: str) -> None:
        with self._case_lock:
            self.case.flow_stage = stage
        self._emit({"type": "stage_update", "stage": stage})

    def set_caller_contact(self, raw: Optional[str]) -> None:
        """設定報案人聯繫方式，並記錄號碼格式檢查結果。

        照實存下報案人講的內容（不竄改、不追問，依 2026-09-16 決定），
        只另外標記 caller_contact_valid/reason 讓後台與受理員看得到。
        """
        digits, valid, reason = validate_phone_number(raw)
        with self._case_lock:
            self.case.caller_contact = raw or None
            self.case.caller_contact_valid = valid
            self.case.caller_contact_reason = reason
        if valid is False:
            # 只寫 log、不對報案人唸出來、不追問（2026-09-16 決定）。
            # 引擎本身不知道 session id（前綴由 sop_api_server 的 QueuedIO119 掛），
            # 所以這裡用固定標籤，別假裝有 sid。
            print(f"[SOP119][caller_contact] ⚠️  {raw} — {reason}", flush=True)

    def _debug_print(self, label: str, content: Any) -> None:
        if self._debug:
            print(f"[DEBUG][{label}] {content}", file=sys.stderr, flush=True)

    # ── LLM 每輪通用抽取 + 摘要更新 ──────────────────────────────────────────

    def _apply_extracted_fields(self, extracted: Dict[str, Any]) -> None:
        """將跨欄位抽取結果合併進 case（空欄位優先填入，地址允許升級）。"""
        _BOOL_FIELDS = {"consciousness", "breathing", "caller_is_patient"}
        _RESCUE_FIELDS = RESCUE_EXCLUSIVE_FIELDS - {"is_ohca"}
        _INTERNAL_OVERWRITE_FIELDS = {
            "report_request_type",
            "field_report_content",
            "support_vehicle_type",
            "support_vehicle_count",
            "support_request_confirmed",
            "has_additional_request",
        }
        _FIRE_OVERWRITE_FIELDS = {
            "fire_or_smoke",
            "smoke_color",
            "burning_object",
            "fire_trend",
            "fire_category",
            "caller_position",
            "caller_role",
            "people_trapped",
            "trapped_count",
            "building_total_floors",
            "fire_floor",
            "fire_spread",
            "building_layout",
            "factory_scale_type",
            "factory_people_present",
            "hazardous_materials",
            "vehicle_count",
            "vehicle_occupants",
            "vehicle_occupant_count",
            "road_type",
            "outdoor_fire_type",
            "nearby_water_source",
            "affected_targets",
            "fire_incident_type",
            "building_type_code",
            "has_flame",
            "smoke_color_code",
            "has_explosion",
            "spread_risk",
            "people_trapped_code",
            "building_floors_code",
            "fire_floor_code",
            "building_structure",
            "burn_area_code",
            "access_water_info",
            "non_building_fire",
            "vehicle_wildfire_code",
            "minor_fire_code",
            # 垂片 A 照 0929 xlsx 新增的文字欄位
            "place_usage",
            "trapped_status",
            "door_response",
            "building_construction",
            "odor",
            "explosion_status",
            # 垂片 B1 照 0929 xlsx 新增的文字欄位
            "fire_origin_part",
            "engine_off_status",
            "injury_status",
            "cargo",
            "extinguish_status",
            "vehicle_motion",
            "plate_number",
            # 垂片 C 照 0929 xlsx 新增的文字欄位
            "alarm_status",
            "source_located",
            "target_object",
            # 各垂片共用的是否延燒、燃燒面積（1106 xlsx）
            "spread_reached",
            "burning_area",
            # 垂片 B1 照 1013 xlsx 新增（建築物類型由次案類代碼換算，不在這裡）
            "vehicle_kind",
            "vehicle_model",
            "vehicle_power",
            "vehicle_power_motorcycle",
            "bicycle_type",
        }

        from fire_tab_map_119 import FIRE_IDENTITY_CODE_FIELDS

        identity_updates: Dict[str, Any] = {}  # 本輪 LLM 抽到的次案類代碼
        for key, val in extracted.items():
            if val is None:
                continue
            # 派遣等級由語意標籤換算，不讓模型直接寫 level。
            if key in ("level", "fire_level_signals"):
                continue
            current = getattr(self.case, key, None)
            shared_here = (
                (key in DISASTER_SHARED_FIELDS and self.case.main_category == "災害")
                or (key in EMERGENCY_SHARED_FIELDS and self.case.main_category == "緊急救援")
            )

            # 專屬欄位只允許在對應案件流程寫入，避免 LLM 跨類型污染 JSON。
            # 災害、緊急救援共用的欄位（DISASTER_SHARED_FIELDS、EMERGENCY_SHARED_FIELDS）在該大類也可以寫入。
            if key in EMERGENCY_EXCLUSIVE_FIELDS and self.case.main_category != "緊急救援":
                continue
            if (
                key in _RESCUE_FIELDS
                and self._fields_category() != "救護"
                and not shared_here
            ):
                continue
            # 救護的病徵、主訴各有自己的欄位，「發生了什麼事」只給緊急救援
            if key == "incident_description" and self.case.main_category != "緊急救援":
                continue
            if (
                key in _FIRE_OVERWRITE_FIELDS
                and self.case.main_category != "火警"
                and not shared_here
            ):
                continue
            if (
                key in DISASTER_EXCLUSIVE_FIELDS
                and self.case.main_category != "災害"
                and not shared_here
            ):
                continue
            if key in COMPLAINT_FIELDS:
                if self.case.main_category != COMPLAINT_MAIN:
                    continue
                # LLM 有時回字串 "null"（11/25 912 實測場所名稱記成 null）
                if isinstance(val, str) and val.strip().lower() in ("", "null", "none"):
                    continue
                # 需要回覆、聯絡方式只收回答那兩題的話：
                # 回答「姓名及聯繫方式」時講「電話0912…」會被當成要用電話回覆（11/25 實測）
                if key in ("need_reply", "reply_method"):
                    from complaint_flow_119 import NEED_REPLY_QUESTION, REPLY_METHOD_QUESTION

                    asking = getattr(self, "_pending_extract_question", None) or ""
                    if asking not in (NEED_REPLY_QUESTION, REPLY_METHOD_QUESTION):
                        continue
                # 固定說法允許報案人後面改口（例如需要回覆先說不用、後來又說要）
                setattr(self.case, key, val)
                continue

            # 胎數不是傷病患人數（「三胞胎」屬 multiple_pregnancy）。
            if key == "patient_count" and looks_like_pregnancy_count(val):
                self._debug_print("patient_count_rejected", val)
                continue
            if (
                key in _INTERNAL_OVERWRITE_FIELDS
                and self.case.call_type != "局內回報"
            ):
                continue

            if key == "ImportantCase":
                # 通用重要性允許依本輪明確新證據升級或降級。
                if (
                    not isinstance(val, bool)
                    and isinstance(val, int)
                    and val in (0, 1, 2)
                ):
                    self.case.ImportantCase = important_case_level(self.case.ImportantTag, val)
                continue

            if key == "ImportantTag":
                self.case.ImportantTag = merge_important_tags(
                    self.case.ImportantTag,
                    val,
                )
                # 這一輪標上 OHCA 的話，重要程度跟著變成 2
                self.case.ImportantCase = important_case_level(
                    self.case.ImportantTag, self.case.ImportantCase,
                )
                continue

            if key == "NeedPolice":
                # 只有抽取器確認為明確布林證據時才覆蓋先前結果。
                if isinstance(val, bool):
                    self.case.NeedPolice = val
                continue

            if key == "call_type":
                # 通話模式由主流程的確定性判斷建立；LLM 只可維持既有局內回報。
                if self.case.call_type == "局內回報" and val == "局內回報":
                    self.case.call_type = val
                continue

            if key in _INTERNAL_OVERWRITE_FIELDS:
                # 局內回報需要接受覆誦更正，也要能處理同一通電話的下一項需求。
                setattr(self.case, key, val)
                continue

            if key in _FIRE_OVERWRITE_FIELDS:
                # 火災資訊以本輪明確新證據為準，允許報案人後續補充或更正。
                setattr(self.case, key, val)
                if key in FIRE_IDENTITY_CODE_FIELDS:
                    identity_updates[key] = val
                if key == "people_trapped_code" and val in (0, 1):
                    self.case.people_trapped = bool(val)
                elif key == "people_trapped" and isinstance(val, bool):
                    self.case.people_trapped_code = 1 if val else 0
                elif key == "spread_risk" and val in (0, 1):
                    self.case.fire_spread = bool(val)
                elif key == "fire_spread" and isinstance(val, bool):
                    self.case.spread_risk = 1 if val else 0
                continue

            if key in _RESCUE_FIELDS:
                # 救護資訊跟火警一樣以報案人最新講的為準：報案人改口（例如「剛剛還醒著，現在叫不醒了」
                # 「不是熱水，是熱油」）要跟著改。
                # 已知限制：抽取一次只看一句話，報案人是「補充」（「還有熱油」）時前面的內容會被蓋掉。
                setattr(self.case, key, val)
                continue

            if key in EMERGENCY_EXCLUSIVE_FIELDS:
                # 緊急救援跟救護一樣以報案人最新講的為準，報案人改口要跟著改。
                setattr(self.case, key, val)
                continue

            if key in DISASTER_EXCLUSIVE_FIELDS - {"disaster_trapped_count"}:
                # 固定說法允許報案人後面改口。
                setattr(self.case, key, val)
                continue
            if key == "disaster_trapped_count":
                # 人數已經記下就不蓋掉，除非這一輪就是在回答「有幾個人被困住？」。
                from disaster_flow_119 import TRAPPED_COUNT_QUESTION
                asking_count = (getattr(self, "_pending_extract_question", None) or "") == (
                    TRAPPED_COUNT_QUESTION
                )
                if current and not asking_count:
                    continue
                setattr(self.case, key, val)
                continue

            if key in _BOOL_FIELDS:
                # 布林欄位：僅在尚未填入時寫入，後續專項問答可覆蓋
                if current is None:
                    setattr(self.case, key, val)
                continue

            if key == "address":
                new_addr = clean_address_fragment(str(val).strip())
                if not is_usable_address(new_addr):
                    continue
                # 地址流程結束後不再改寫已成立的地點。規則路徑本來就有這道
                # 檢查（_apply_location_rules），LLM 路徑漏了——派遣後的閒聊
                # 一樣會進 extract_slots，照樣改得動 case.address。
                # 例外：只改門牌號（「不是，32號」）仍合回既有路名；地標、路燈沒有路名可合，不適用。
                if (
                    self._address_locked
                    and is_usable_address(current)
                    and (
                        not is_house_number_only(new_addr)
                        or self.case.location_type in ("landmark", "streetlight")
                    )
                ):
                    continue
                if self._is_same_place_as_current(new_addr):
                    continue
                if not is_usable_address(current):
                    self.case.address = new_addr
                    self._adopt_llm_location_type(extracted)
                    continue
                merged = merge_address(str(current), new_addr)
                if is_usable_address(merged) and merged != current:
                    self.case.address = merged
                    if merged == new_addr:
                        # 舊地址被整個換掉（殘缺片段被地標名取代），
                        # 型別要跟著走，否則內容是地標、type 卻還是 address，
                        # 拿去當門牌驗證必然查無。
                        self._adopt_llm_location_type(extracted)
                continue

            if key == "address_number":
                new_num = extract_address_number(str(val).strip())
                if not new_num or new_num == current:
                    continue
                # 地標、路燈確認後，覆誦念過的門牌常被下一輪抽回來；不可拿來重組地址，
                # 不然「板橋區圖書館（…）」會被換成「新北市板橋區篤行路二段133號」
                if self._address_locked and self.case.location_type in ("landmark", "streetlight"):
                    continue
                self.case.address_number = new_num
                district = (
                    self.case.address_district
                    or extract_address_district(self.case.address or "")
                )
                road = (
                    self.case.address_road
                    or extract_address_road(self.case.address or "")
                )
                rebuilt = compose_street_address(
                    district, road, new_num, existing=self.case.address,
                )
                if rebuilt:
                    self.case.address = rebuilt
                    if district:
                        self.case.address_district = district
                    if road:
                        self.case.address_road = road
                continue

            # 其他字串欄位：空欄位才填入
            if not current:
                setattr(self.case, key, val)

        if identity_updates and self.case.main_category == "火警":
            self._sync_fire_sub_category_from_identity_codes(identity_updates)
        if self.case.main_category == "火警":
            from fire_level_119 import raise_fire_level

            raise_fire_level(self.case, extracted.get("fire_level_signals"))

    def _is_same_place_as_current(self, new_addr: str) -> bool:
        """新抽到的地址是不是「同一個地方的另一種講法」。

        2026-09-07 17:04 實測：報案人說「永和區永鎮路128號」，addrCheck 回
            「永鎮路128號」查無此路名，已依讀音修正為「永貞路128號」
        流程採用了正規化後的永貞路、覆誦也唸永貞路、報案人答「對。是的。」——
        然後**逐輪 LLM 從原話又抽一次「永鎮路」把它蓋回去**，存檔存了一條
        不存在的路。派遣資料就是錯的。

        判準是拿映射表把新地址正規化，看是不是就是現在這個。報案人真的改
        地址時兩者不會相等，所以不會擋掉正常的更正。
        """
        current = (self.case.address or "").strip()
        if not current or not new_addr:
            return False
        if new_addr.strip() == current:
            return True
        try:
            mapped = get_location_mapper().map_location(new_addr)
        except Exception as exc:
            self._debug_print("same_place_check_error", exc)
            return False
        return bool(mapped) and mapped.strip() == current

    def _adopt_llm_location_type(self, extracted: Dict[str, Any]) -> None:
        """採用 LLM 的地址時，型別要一起採用。

        `location_type` 走的是「空欄位才填入」的字串規則，所以一旦
        case.location_type 已經是 address，之後 LLM 說這是地標也改不動。
        地址內容換成地標名、type 卻停在 address，就會拿地標去做門牌驗證。
        """
        new_type = extracted.get("location_type")
        if new_type in {"address", "intersection", "landmark", "highway", "mrt"}:
            self.case.location_type = new_type

    def _sync_fire_sub_category_from_identity_codes(self, updates: Dict[str, Any]) -> None:
        """
        LLM 本輪從報案人的話抽到次案類代碼 → 換算成次案類名稱寫入 sub_category
        （例如 vehicle_wildfire_code = 1 → 機車）。只看本輪抽到的代碼，不依目前垂片推算；
        換到別張垂片的次案類時，由 _maybe_reclassify_sub 的「次案類決定垂片」檢查負責換垂片。
        建築物火警（A）和輕微火警（C）之間只看火煙狀況，LLM 的代碼不能直接換：
        在 C 聽到建築物類（例如「住大樓」）→ 記到建築物類型（倉庫等工廠類記到工廠類型），次案類不動。
        """
        from fire_tab_map_119 import (
            TAB_A,
            is_between_building_and_minor,
            set_building_or_factory_type,
            subtype_name_for_code,
            tab_for_subtype,
        )

        if self._manual_category:
            # 受理員手動指定過案類（2026-12-01）：代碼照記，次案類不跟著改
            return
        for field, value in updates.items():
            name = subtype_name_for_code(field, value)
            if not name or name == self.case.sub_category:
                continue
            name_tab = tab_for_subtype(name)
            if is_between_building_and_minor(self.case.fire_tab, name_tab):
                if name_tab == TAB_A:
                    set_building_or_factory_type(self.case, name)
                continue
            self.case.sub_category = name

    def _apply_location_rules(self, caller_text: str) -> None:
        """以確定性規則補強本輪地點元件，並重組可顯示地址。"""
        text = (caller_text or "").strip()
        if not text:
            return

        district = extract_address_district(text)
        street_components = extract_street_address_components(text)
        roads = extract_intersection_roads(text)
        highway = extract_highway_components(text)
        explicit_type = classify_location_type(text)
        explicit_candidate = (
            clean_address_fragment(text)
            if explicit_type in {"intersection", "highway", "mrt", "landmark"}
            else ""
        )

        with self._case_lock:
            if district:
                self.case.address_district = district

            if explicit_type in {"intersection", "highway", "mrt", "landmark"}:
                # 地址流程結束後，已成立的地點不再被後續對話裡的地標／捷運／
                # 路口字樣覆寫（曾發生「在哪裡產檢？」答「國泰醫院」蓋掉事發
                # 門牌、救護車已派遣仍改到醫院名的情況）。
                # 2026-09-11 實測：覆誦確認同一輪回「對，工廠燒起來了」，此時尚未
                # _address_locked，卻因句含「工廠」被判 landmark，覆寫掉已組好的
                # 「八里區忠八街63號」。完整門牌（路+號）已成立時，一律不讓其他
                # 地址形式覆寫（完整地址優先）。
                has_complete_street = has_complete_street_address(
                    self.case.address_district,
                    self.case.address_road,
                    self.case.address_number,
                )
                if (
                    (self._address_locked or has_complete_street)
                    and is_usable_address(self.case.address)
                ):
                    pass
                else:
                    self.case.location_type = explicit_type
                    if explicit_candidate:
                        self.case.address = explicit_candidate
            elif (
                explicit_type == "address"
                and self.case.location_type in {None, "address"}
                # 地址流程結束後不再讓後續對話改寫已成立的門牌。
                # 2026-09-04 實測：報案人講「我是路人，所以我沒有開車」
                # 被抽成「我是路人路」、「不知道他躺在路邊」被抽成
                # 「不知道他躺在路」，覆蓋掉已派遣的正確地址。
                and not (
                    self._address_locked
                    and is_usable_address(self.case.address)
                )
            ):
                self.case.location_type = "address"
                for key, value in street_components.items():
                    setattr(self.case, key, value)
                # 樓層來源：現有地址優先，沒有才從本輪原話補。
                # case.address 可能是 extract_address_hint 截斷過的殘值
                #（「板橋區南亞南路2段15號3樓」→「板橋區南亞南路2」），
                # 只看它會讓樓層在組地址時就消失（既有行為，0903 亦同）。
                floor_source = self.case.address or ""
                if not self._FLOOR_IN_TEXT_RE.search(floor_source):
                    floor_source = f"{floor_source}{text or ''}"
                partial_address = compose_street_address(
                    self.case.address_district,
                    self.case.address_road,
                    self.case.address_number,
                    existing=floor_source,
                )
                if partial_address:
                    self.case.address = partial_address

            if explicit_type == "intersection" or self.case.location_type == "intersection":
                if roads:
                    if not self.case.intersection_road1:
                        self.case.intersection_road1 = roads[0]
                    elif (
                        roads[0] != self.case.intersection_road1
                        and roads[0] not in self.case.intersection_road1
                        and self.case.intersection_road1 not in roads[0]
                        and not self.case.intersection_road2
                    ):
                        self.case.intersection_road2 = roads[0]
                    if len(roads) > 1:
                        self.case.intersection_road2 = roads[1]

            for key, value in highway.items():
                if value:
                    setattr(self.case, key, value)

            if highway:
                self.case.location_type = "highway"

            if (
                district
                and is_usable_address(self.case.address)
                and district not in (self.case.address or "")
                and self.case.location_type == "address"
            ):
                self.case.address = f"{district}{self.case.address}"

            intersection = build_intersection_address(
                self.case.address_district,
                self.case.intersection_road1,
                self.case.intersection_road2,
            )
            highway_address = build_highway_address(
                self.case.highway_name,
                self.case.highway_direction,
                self.case.highway_kilometer,
            )
            if intersection and self.case.location_type == "intersection":
                self.case.address = intersection
            elif highway_address and self.case.location_type == "highway":
                self.case.address = highway_address

            # 無 LLM 時，仍保留明確的地標、捷運或未完成路口/高速公路原話。
            if (
                not is_usable_address(self.case.address)
                and explicit_type in {"intersection", "highway", "mrt", "landmark"}
            ):
                candidate = clean_address_fragment(text)
                if candidate:
                    self.case.address = candidate

    def _refresh_location_type(self) -> Optional[str]:
        """結合名單與規則校正地點類別，明確規則優先於 LLM 猜測。"""
        # 地址流程結束、上鎖後地點類型就不再改。地標確認後地址是「板橋區圖書館（新北市板橋區篤行路二段133號）」，
        # 重新判斷會被當成一般門牌，接著被後面的對話重組成門牌（11/18 那通就是這樣）。
        if self._address_locked and is_usable_address(self.case.address):
            return self.case.location_type
        address = self.case.address or ""
        try:
            mrt_names = list(load_mrt_location_names())
        except Exception as exc:
            self._debug_print("load_mrt_error", exc)
            mrt_names = []
        try:
            landmark_names = list(load_landmark_names())
        except Exception as exc:
            self._debug_print("load_landmarks_error", exc)
            landmark_names = []
        rule_type = classify_location_type(
            address,
            mrt_names=mrt_names,
            landmark_names=landmark_names,
        )
        with self._case_lock:
            if rule_type:
                self.case.location_type = rule_type
            # 規則判不出來時**不再預設 address**。原本落到 address 就會用
            # type=House 去查，API 把「板橋國小」切成「國小」找路名而查無；
            # 交給 addrCheck 自動判斷（_probe_location_type）反而全中。
            return self.case.location_type

    _LOCATION_MAP_FIELDS = (
        "address",
        "address_district",
        "address_road",
        "intersection_road1",
        "intersection_road2",
        "highway_name",
    )

    def _normalize_location_fields(self, *, include_street: bool = None) -> None:
        """對地址及相關元件執行三輪映射（行政區 → 街路 → 其他）。

        街路映射預設延後：先拿報案人原話問 addrCheck，查無才套 map_street。
        見 `_street_mapping_enabled`。
        """
        mapper = get_location_mapper()
        if mapper is None:
            return
        if include_street is None:
            include_street = self._street_mapping_enabled
        guess = None
        with self._case_lock:
            for field in self._LOCATION_MAP_FIELDS:
                value = getattr(self.case, field, None)
                if not value:
                    continue
                mapped, field_guess = mapper.map_location_detail(
                    value, include_street=include_street
                )
                if field_guess and guess is None:
                    guess = field_guess
                if mapped and mapped != value:
                    setattr(self.case, field, mapped)
        if guess:
            # mapper 回 (原片段, 猜出的區, 分數)；引擎其餘地方只用前兩項。
            self._district_guess = tuple(guess[:2])
            self._district_guess_score = guess[2] if len(guess) > 2 else None
            self._district_guess_sampled = False
            self._debug_print("district_fuzzy_guess", guess)

    def _update_street_address_from_input(self, caller_text: str) -> None:
        """以本輪 LLM + 規則元件增量更新門牌地址。"""
        if self.case.location_type != "address":
            return

        current_address = self.case.address or ""
        incoming: Dict[str, str] = {}

        component_extractor = getattr(
            self._llm,
            "extract_address_components",
            None,
        )
        if callable(component_extractor):
            try:
                llm_result = component_extractor(
                    caller_text,
                    current_address=current_address,
                )
                self._debug_print("extract_address_components", llm_result)
                llm_address = clean_address_fragment(
                    str(llm_result.get("address") or "")
                )
                if llm_address:
                    incoming.update(
                        extract_street_address_components(llm_address)
                    )
                district = extract_address_district(
                    str(llm_result.get("address_district") or "")
                )
                road = extract_address_road(
                    str(llm_result.get("address_road") or "")
                )
                number = extract_address_number(
                    str(llm_result.get("address_number") or "")
                )
                if district:
                    incoming["address_district"] = district
                if road:
                    incoming["address_road"] = road
                if number:
                    incoming["address_number"] = number
            except Exception as exc:
                self._debug_print("extract_address_components_error", exc)

        # 明確規則結果優先，並作為 LLM 不可用時的備援。
        incoming.update(extract_street_address_components(caller_text))

        # 地址流程結束後不再改寫已成立的地點。另外兩條寫入路徑
        # （_apply_extracted_fields 的 "address"、_apply_location_rules）
        # 本來就有這道檢查，這條漏了——鎖只擋得住「整串 address 被換掉」，
        # 擋不住「區/路/號元件被換掉後由 compose_street_address 重組」。
        # 2026-09-16 實測 f91714ac：已派遣的「板橋區南雅南路二段32號5樓」
        # 被後續閒聊句尾的 STT 雜訊「內壢區走路」改成「萬裡區走路32號5樓」。
        # 例外：本輪只抽出門牌號、沒抽出新區／新路時，仍把號合回既有路名。
        if self._address_locked and is_usable_address(self.case.address):
            existing_parts = extract_street_address_components(
                self.case.address or ""
            )
            cur_district = (
                self.case.address_district
                or existing_parts.get("address_district")
            )
            cur_road = (
                self.case.address_road
                or existing_parts.get("address_road")
            )
            incoming_district = incoming.get("address_district")
            incoming_road = incoming.get("address_road")
            if incoming_district and incoming_district != cur_district:
                return
            if incoming_road and incoming_road != cur_road:
                return
            if not incoming.get("address_number"):
                return

        with self._case_lock:
            existing = extract_street_address_components(
                self.case.address or ""
            )
            district = (
                incoming.get("address_district")
                or self.case.address_district
                or existing.get("address_district")
            )
            road = (
                incoming.get("address_road")
                or self.case.address_road
                or existing.get("address_road")
            )
            number = (
                incoming.get("address_number")
                or self.case.address_number
                or existing.get("address_number")
            )
            self.case.address_district = district
            self.case.address_road = road
            self.case.address_number = number
            rebuilt = compose_street_address(
                district,
                road,
                number,
                existing=self.case.address,
            )
            if rebuilt:
                self.case.address = rebuilt

    def _try_extract_address(self, caller_text: str) -> bool:
        """專項地址抽取：規則備援 → LLM（不依賴當前問答類型）。"""
        if not (caller_text or "").strip():
            return False
        # 地址已成立並上鎖後，抽到什麼都會被 _apply_extracted_fields 的鎖擋掉，
        # 但這裡每輪仍要付 1-2 次 extract_address 的 LLM 成本（實測每次
        # 300-550ms）。派遣後的閒聊佔一通電話大半的輪數，這是純空轉。
        if self._address_locked and is_usable_address(self.case.address):
            return True

        # 1) 規則備援（快速、對「地址在…」口語最穩）
        hinted = extract_address_hint(caller_text)
        # 路燈、電線桿：模型的地址規則只抽門牌、地標，先用規則抓。電線桿遇到同一句有門牌就以門牌為準；
        # 路燈一律用路燈（「路燈999999這邊」有「路」和數字，門牌規則會誤抓整句）
        marker = extract_streetlight_or_pole(caller_text)
        # 前面提過路燈、這句只講數字（「811198」）：接成路燈編號
        if not marker and self._awaiting_streetlight_number:
            number = extract_streetlight_number_only(caller_text)
            if number:
                marker = "路燈" + number
        if marker and (marker.startswith("路燈") or not is_street_address(hinted or "")):
            self._awaiting_streetlight_number = False
            with self._case_lock:
                self._apply_extracted_fields({"address": marker})
            self._debug_print("extract_address_streetlight_or_pole", marker)
            return is_usable_address(self.case.address)
        # 提到路燈但沒講 6 碼編號，句子裡也沒有其他路名、門牌：先記下來等編號，不往下抽
        # （「我這邊有一個路燈」往下抽會把「有一個路」當成路名，接著問哪一區、幾號）
        if "路燈" in caller_text and not re.search(
            r"[路街巷弄段號]|大道", re.sub(r"路燈|編號|號碼", "", caller_text)
        ):
            self._awaiting_streetlight_number = True
            self._debug_print("extract_address_streetlight_without_number", caller_text)
            return False
        if is_usable_address(hinted):
            self._awaiting_streetlight_number = False
            with self._case_lock:
                self._apply_extracted_fields({"address": hinted})
            self._debug_print("extract_address_rule", hinted)
            return is_usable_address(self.case.address)

        if self._llm is None:
            return False

        # 2) LLM 抽取（先原文、再帶地址問題上下文）
        # 原文那次若已與欄位分組同時送出，這裡只取回結果，仍先於帶問題的那次。
        include_floor = address_ask_should_include_floor(self.case.full_caller_text())
        try:
            false_fut = self._prefetch_address_false
            if false_fut is not None and self._prefetch_address_false_text == caller_text:
                result = false_fut.result()
            else:
                result = self._llm.extract_address(
                    caller_text, use_question=False, include_floor=include_floor,
                )
            addr = result.get("address")
            if not is_usable_address(addr):
                result = self._prefetched_address_true(caller_text, include_floor)
                addr = result.get("address")
            self._debug_print("extract_address_llm", result)
            if not is_usable_address(addr):
                return False
            with self._case_lock:
                self._apply_extracted_fields({"address": addr})
            return is_usable_address(self.case.address)
        except Exception as e:
            self._debug_print("extract_address_error", e)
            return False

    def _clear_unusable_address(self) -> None:
        """若 address 為空或「未知」等佔位，清成 None，避免進入錯誤複讀。"""
        with self._case_lock:
            if not is_usable_address(self.case.address):
                self.case.address = None

    def _resolve_address_correction(
        self,
        caller_text: str,
        question: str,
        current_address: str,
    ) -> Optional[str]:
        """
        地址確認環節：從報案人回答中抽取並合併更精確地址。

        報案人常不回「是/否」，而是直接補門牌，如「連城路347巷1弄2號附近」；
        或否認後改報「不是，民權街二段87號一樓」。
        """
        spoken_clean = clean_address_fragment(caller_text)
        if not looks_like_address_response(caller_text) and not is_house_number_only(
            spoken_clean
        ):
            return None

        candidates: List[str] = []
        hinted = extract_address_hint(caller_text)
        if hinted:
            candidates.append(hinted)
        if is_house_number_only(spoken_clean):
            candidates.append(spoken_clean)

        confirmed_false = False
        if self._llm is not None:
            include_floor = address_ask_should_include_floor(self.case.full_caller_text())
            try:
                llm_addr = self._prefetched_address_true(
                    caller_text, include_floor,
                ).get("address")
                if llm_addr:
                    candidates.append(llm_addr)
                confirm_result = self._prefetched_confirmation(
                    question=question,
                    caller_text=caller_text,
                    current_address=current_address,
                )
                if confirm_result.get("confirmed") is False:
                    confirmed_false = True
                new_addr = confirm_result.get("new_address")
                if new_addr:
                    candidates.append(new_addr)
            except Exception as e:
                self._debug_print("address_correction_error", e)

        # 規則：開頭否定也視為更正（LLM 未判出 confirmed=false 時備援）
        t = (caller_text or "").strip()
        if re.match(r"^(?:不是|不對|不对|錯了|错了)", t):
            confirmed_false = True

        cleaned_cands = [
            clean_address_fragment(c) for c in candidates if c
        ]
        # 純巷弄補述不是「新地址」。報案人在覆誦時說「還有136巷8弄」，
        # 這裡曾把它合併成「新北市板橋區還有136巷8弄」，路名整個消失、
        # 覆誦又唸回「光武街16號」，報案人連講三次都沒被接住。
        # 巷弄補述由 _merge_lane_into_road 併回路名處理。
        cleaned_cands = [
            c for c in cleaned_cands
            if extract_address_road(c) or not extract_lane_alley(c)
        ]
        cleaned_cands = [c for c in cleaned_cands if is_usable_address(c)]
        if not cleaned_cands:
            return None

        # 明確否認舊址時：優先採用含門牌的新址整段替換
        if confirmed_false:
            street_cands = [c for c in cleaned_cands if is_street_address(c)]
            pick = (street_cands or cleaned_cands)[0]
            # 取資訊量較大的門牌候選
            for c in (street_cands or cleaned_cands):
                if len(re.sub(r"\s+", "", c)) > len(re.sub(r"\s+", "", pick)):
                    pick = c
            if pick and re.sub(r"\s+", "", pick) != re.sub(
                r"\s+", "", current_address or ""
            ):
                if not is_street_address(pick) and is_house_number_only(pick):
                    return merge_address(current_address, pick)
                return pick

        merged = current_address
        changed = False
        for cand in cleaned_cands:
            next_addr = merge_address(merged, cand)
            if next_addr and next_addr != merged:
                merged = next_addr
                changed = True

        return merged if changed else None

    def _address_is_mobile_district_only(self) -> bool:
        """行動預填目前仍只有行政區，還沒被更完整的地址換掉。"""
        return bool(
            self._mobile_district_prefill
            and is_bare_district_or_city(self.case.address)
        )

    def _ensure_address_from_caller_history(self) -> None:
        """從已有報案人輸入中補抽地址（含第一輪），用於跳過地址詢問。"""
        self._clear_unusable_address()
        # 行動預填的區名也算 usable，但不能因此跳過歷史裡更完整的地址。
        if (
            is_usable_address(self.case.address)
            and not self._address_is_mobile_district_only()
        ):
            # 市話核對前保持 API 原文，不要先被映射表改寫。
            if not self._incoming_address_pending:
                self._normalize_location_fields()
            return
        for text in self.case.caller_texts():
            if self._try_extract_address(text):
                self._normalize_location_fields()
                if not self._address_is_mobile_district_only():
                    return
        blob = self.case.full_caller_text()
        if blob:
            self._try_extract_address(blob)
        self._clear_unusable_address()
        self._normalize_location_fields()

    def _address_extract_reaches_llm(self, caller_text: str) -> bool:
        """與 _try_extract_address 走到 LLM 之前的規則相同，但不改 case。"""
        if self._llm is None or not (caller_text or "").strip():
            return False
        if self._address_locked and is_usable_address(self.case.address):
            return False
        hinted = extract_address_hint(caller_text)
        marker = extract_streetlight_or_pole(caller_text)
        if not marker and self._awaiting_streetlight_number:
            number = extract_streetlight_number_only(caller_text)
            if number:
                marker = "路燈" + number
        if marker and (marker.startswith("路燈") or not is_street_address(hinted or "")):
            return False
        if "路燈" in caller_text and not re.search(
            r"[路街巷弄段號]|大道", re.sub(r"路燈|編號|號碼", "", caller_text)
        ):
            return False
        if is_usable_address(hinted):
            return False
        return True

    def _submit_turn_llm(self, fn):
        """把一次抽取丟進組間執行緒池。worker 不在池裡再等待，避免同池死鎖。"""
        parent_name = threading.current_thread().name

        def run():
            worker = threading.current_thread()
            original_name = worker.name
            worker.name = parent_name
            try:
                return fn()
            finally:
                worker.name = original_name

        return _get_group_pool().submit(run)

    def _arm_confirm_llm(
        self,
        question: str,
        current_address: str,
        *,
        with_address_true: bool,
    ) -> None:
        """確認輪在提問前記下問句與當時的地址。這兩項不看本輪抽取結果。"""
        self._confirm_llm_context = {
            "question": question,
            "current_address": current_address,
            "with_address_true": with_address_true,
        }

    def _clear_turn_llm_prefetch(self) -> None:
        self._confirm_llm_context = None
        self._prefetch_address_false = None
        self._prefetch_address_false_text = None
        self._prefetch_address_true = None
        self._prefetch_address_true_text = None
        self._prefetch_confirmation = None
        self._prefetch_confirmation_key = None

    def _begin_turn_llm_prefetch(self, caller_text: str) -> None:
        """與欄位分組同時送出輸入已固定的 LLM。寫回仍在原位置。"""
        self._prefetch_address_false = None
        self._prefetch_address_false_text = None
        self._prefetch_address_true = None
        self._prefetch_address_true_text = None
        self._prefetch_confirmation = None
        self._prefetch_confirmation_key = None
        if self._llm is None:
            return
        if self._address_extract_reaches_llm(caller_text):
            include_floor = address_ask_should_include_floor(self.case.full_caller_text())
            self._prefetch_address_false_text = caller_text
            self._prefetch_address_false = self._submit_turn_llm(
                lambda text=caller_text, include_floor=include_floor: self._llm.extract_address(
                    text, use_question=False, include_floor=include_floor,
                )
            )
        ctx = self._confirm_llm_context
        if not ctx:
            return
        question = str(ctx.get("question") or "")
        current_address = str(ctx.get("current_address") or "")
        self._prefetch_confirmation_key = (question, caller_text, current_address)
        self._prefetch_confirmation = self._submit_turn_llm(
            lambda question=question, text=caller_text, current_address=current_address: (
                self._llm.extract_confirmation(
                    question=question,
                    caller_text=text,
                    current_address=current_address,
                )
            )
        )
        spoken_clean = clean_address_fragment(caller_text)
        if ctx.get("with_address_true") and (
            looks_like_address_response(caller_text)
            or is_house_number_only(spoken_clean)
        ):
            include_floor = address_ask_should_include_floor(self.case.full_caller_text())
            self._prefetch_address_true_text = caller_text
            self._prefetch_address_true = self._submit_turn_llm(
                lambda text=caller_text, include_floor=include_floor: self._llm.extract_address(
                    text, use_question=True, include_floor=include_floor,
                )
            )

    def _prefetched_confirmation(
        self,
        *,
        question: str,
        caller_text: str,
        current_address: str,
    ) -> Dict[str, Any]:
        key = (question, caller_text, current_address)
        fut = self._prefetch_confirmation
        if fut is not None and self._prefetch_confirmation_key == key:
            return fut.result()
        return self._llm.extract_confirmation(
            question=question,
            caller_text=caller_text,
            current_address=current_address,
        )

    def _prefetched_address_true(self, caller_text: str, include_floor: bool) -> Dict[str, Any]:
        fut = self._prefetch_address_true
        if fut is not None and self._prefetch_address_true_text == caller_text:
            return fut.result()
        return self._llm.extract_address(
            caller_text, use_question=True, include_floor=include_floor,
        )

    def _extract_all_fields_from_reply(
        self,
        caller_text: str,
        question: Optional[str] = None,
    ) -> None:
        """
        對單則報案人回答依案件類型抽取欄位並填入空欄位。

        原則：
        - 每一則回答都走 LLM，但只抽通用欄位與目前案件類型欄位
        - 局內回報欄位只在 call_type=局內回報時抽取
        - 生命征象可用規則校正（避免誤填導致 OHCA 誤判）
        - 僅當 LLM 不可用時，才用規則備援填患者/孕產欄位
        """
        if not (caller_text or "").strip():
            return

        # 市話核對前，整輪抽取都不得改寫 API 地址。
        incoming_snapshot = self._incoming_address_snapshot()
        # 這句之前的地址欄位：這句只提到路燈、沒講編號時要放回去
        address_before = {
            name: getattr(self.case, name)
            for name in (
                "address", "location_type", "address_district", "address_road", "address_number",
            )
        }
        qa_question = self._get_last_assistant_question() if question is None else question
        # 受困人數只在回答那一題時允許改寫，抽取當下先記住這輪的問題。
        self._pending_extract_question = qa_question
        # 回報不照報案人的話抽地址、報案人住址（11/23 使用者決定）：
        # 地址抽取是給一般報案用的，回報的講法會被抽錯——「我要回報南雅南路…」抽成「要回報南雅南路」、
        # 「我是溪崑9號」的 9號 蓋掉門牌、「我是大觀6號」變成報案人住址（11/23 當天 22 通回報有 5 通抽錯）。
        # 地址格改在對上案件時填案件的地址（見 _apply_matched_report_case），對不上就空著。
        # 查案件用的地址是另外從原話挑的（見 _lookup_report_case），不受影響。
        is_report = self.case.main_category == "回報"
        if is_report:
            # 回報電話每句話（含開場那句）都找名單上的代號，記進「回報單位代號」，以最後講的為準。
            # 之後只講地址的那句就能帶著代號一起查（11/23 實測 ea22c672：開場講「我這邊是大觀6號」，
            # 下一句只講地址，查到 3 件就轉專人；帶上代號只會剩 1 件）
            spoken_code = find_listed_unit_code(caller_text)
            if spoken_code:
                with self._case_lock:
                    self.case.report_unit_code = unit_code_as_listed(spoken_code)

        # 1) LLM 全欄位抽取（主路徑，每輪必做）
        if self._llm is not None:
            try:
                # 火警：告訴抽取器目前是哪張垂片，只抽這張垂片用得到的欄位
                extract_kwargs: Dict[str, Any] = {
                    "question": qa_question,
                    "main_category": self._fields_category(),
                    "call_type": self.case.call_type,
                }
                if self.case.main_category == "火警":
                    extract_kwargs["fire_tab"] = self.case.fire_tab
                # 救護、緊急救援：告訴抽取器目前是哪個次案類，只抽這個次案類用得到的欄位；
                # 同一欄位在不同次案類參考範圍不同時照次案類抽
                if self._fields_category() in ("救護", "緊急救援"):
                    extract_kwargs["sub_category"] = self.case.sub_category
                if self._report_allowed_fields is not None:
                    extract_kwargs["allowed_fields"] = self._report_allowed_fields
                # 回報不抽地址。其餘輪次把輸入已固定的地址／確認請求與欄位分組同時送出。
                if not is_report:
                    self._begin_turn_llm_prefetch(caller_text)
                extracted = self._llm.extract_general_fields(
                    caller_text,
                    **extract_kwargs,
                )
                self._debug_print("general_extract", {
                    "question": qa_question,
                    "caller_text": caller_text,
                    "extracted": extracted,
                })
                if is_report:
                    # 地址、區、路、號、地點型態等全部不收（只擋「地址」不夠：
                    # 11/23 實測 ea22c672，「大觀6號」的大觀被當路名、下一句的 15號 被當門牌，拼成「板橋區大觀15號」）
                    for name in (*self._INCOMING_ADDRESS_FIELDS, "caller_address"):
                        extracted.pop(name, None)
                with self._case_lock:
                    self._apply_extracted_fields(extracted)
            except Exception as e:
                self._debug_print("general_extract_error", e)
        else:
            # LLM 不可用：規則備援
            hints = extract_patient_info_hint(caller_text)
            if hints:
                with self._case_lock:
                    self._apply_extracted_fields(hints)
            preg_hints = extract_pregnancy_info_hint(caller_text)
            if preg_hints:
                with self._case_lock:
                    self._apply_extracted_fields(preg_hints)

        # 2) 全類型重要標籤規則補強（每輪執行、白名單、追加去重）
        matched_tags = match_important_tags(caller_text)
        if matched_tags:
            with self._case_lock:
                self._apply_extracted_fields({"ImportantTag": matched_tags})

        # 3) 生命征象規則校正（僅填補空值 / 校正明顯誤填風險）
        # 救護、緊急救援照 xlsx 垂片抽取，這段關鍵字的詞已經寫進意識、呼吸的抽取規則，不跑
        #（救護 11/02、緊急救援 11/06 使用者決定）
        xlsx_vitals = self._fields_category() in ("救護", "緊急救援")
        vital_hints = extract_vital_signs_hint(caller_text) if not xlsx_vitals else {}
        if vital_hints:
            with self._case_lock:
                self._apply_extracted_fields(vital_hints)

        # 救護、緊急救援照 xlsx 垂片抽取，不用這段關鍵字補是／否：
        # 呼吸要存 xlsx 的文字（未知／有呼吸／呼吸不正常／無呼吸），不能被改寫成是／否
        if qa_question and not xlsx_vitals:
            for slot, keywords in (
                ("consciousness", ("意識", "意识", "清醒", "反應", "反应", "捏", "肩膀")),
                ("breathing", ("呼吸",)),
            ):
                if any(k in qa_question for k in keywords):
                    val = parse_vital_slot(slot, caller_text, qa_question)
                    if val is not None:
                        with self._case_lock:
                            if getattr(self.case, slot) is None:
                                setattr(self.case, slot, val)

        # 4) 專項地址抽取（規則 + LLM）；回報不抽
        if is_report:
            self._pending_extract_question = None
            return
        self._try_extract_address(caller_text)
        if self._awaiting_streetlight_number and "路燈" in caller_text:
            # 這句只提到路燈、還沒講編號：這句不是門牌，把地址欄位放回這句之前的樣子，
            # 也不用門牌規則拆這句（不然「有一個路燈」會被拆出路名「有一個路」）
            with self._case_lock:
                for name, value in address_before.items():
                    setattr(self.case, name, value)
        else:
            self._apply_location_rules(caller_text)
            self._refresh_location_type()
            self._update_street_address_from_input(caller_text)
            self._normalize_location_fields()
        self._restore_incoming_address(incoming_snapshot)
        self._pending_extract_question = None

    def _after_caller_input(
        self,
        caller_text: str,
        question: Optional[str] = None,
    ) -> None:
        """每輪報案人輸入後觸發：LLM 全欄位抽取 + 案情摘要更新。"""
        if not (caller_text or "").strip():
            return

        self._extract_all_fields_from_reply(caller_text, question=question)
        self._maybe_reclassify_main()
        if self.case.main_category == "火警":
            self._refresh_fire_subtype_from_bert()
        if self.case.main_category == "災害":
            self._refresh_disaster_subtype_from_bert()
        # 檢舉投訴的次案類由投訴項目的回答定（handlers/檢舉投訴通用.py），不跑這裡的硬規則：
        # 表上沒有檢舉投訴的詞，跑了反而會把已定的疑似次案類清掉
        if self.case.main_category in ("緊急救援", "其他案類"):
            self._refresh_hard_subcategory_only()
        switched = self._maybe_reclassify_sub()
        if self.case.main_category == "火警":
            # 次案類可能剛改判，用新的初始等級再升一次（不會降）。
            from fire_level_119 import raise_fire_level

            with self._case_lock:
                raise_fire_level(self.case)
        self._update_case_summary()
        self._extracted_caller_count = len(self._iter_caller_qa_pairs())
        self._notify_case_update()
        if switched is not None:
            raise SubCategorySwitched(switched[0], switched[1])

    def _update_case_summary(self) -> None:
        """每輪更新案情摘要：LLM 優先，失敗則規則備援。"""
        with self._case_lock:
            caller_texts = self.case.caller_texts()
            filled_fields = self.case.filled_fields_for_summary()

        if not caller_texts and not filled_fields:
            return

        summary = ""
        if self._llm is not None:
            try:
                summary = self._llm.generate_summary(caller_texts, filled_fields)
                self._debug_print("summary", summary)
            except Exception as e:
                self._debug_print("summary_error", e)
        else:
            summary = build_fallback_summary(caller_texts, filled_fields)

        if not summary and self._llm is not None:
            summary = build_fallback_summary(caller_texts, filled_fields)

        if summary:
            with self._case_lock:
                self.case.case_summary = summary

    def observe_utterance(self, role: str, text: str) -> Dict[str, Any]:
        """轉接專人後旁聽：append transcript，抽取 SOP、更新摘要，不產生對話。"""
        self._bridged = True
        role_n = (role or "").strip().lower()
        if role_n not in {"caller", "agent"}:
            raise ValueError("role must be 'caller' or 'agent'")
        text_n = (text or "").strip()
        if not text_n:
            raise ValueError("text must not be empty")

        before = self.case.to_dict()
        with self._case_lock:
            self.case.transcript.append({"role": role_n, "text": text_n})
        if role_n == "caller":
            self._extract_all_fields_from_reply(text_n, question="")
            self._update_case_summary()
        self._notify_case_update()
        after = self.case.to_dict()
        updated = sorted(
            k for k in after if k != "transcript" and before.get(k) != after[k]
        )
        return {
            "updated_fields": updated,
            "transcript_size": len(self.case.transcript),
            "case_summary": self.case.case_summary,
        }

    # ── 人工接手後（2026-12-01）────────────────────────────────────────────────

    def mark_human_handling(self) -> None:
        """真人受理員接手：AI 不再說話，案件的處理模式記成 human。"""
        self._bridged = True
        with self._case_lock:
            self.case.model = "human"

    def process_observed_batch(self, caller_text: str, question: Optional[str]) -> None:
        """
        人工接手後的批次處理：把這段時間累積的報案人的話併成一次，
        跑跟 AI 受理每輪相同的更新（_after_caller_input）：欄位抽取、地址、重要標籤、
        主／次案類改判、火警等級。不產生對話；案類改判不拋例外（沒有流程要重來）。
        摘要由呼叫端用含真人受理員的逐字稿另外算。
        受理員手動換過案類後，不再自動改判案類，只抽欄位。
        """
        if not (caller_text or "").strip():
            return
        # AI 受理時最後一輪留下的確認／地址預取，跟真人的問題無關
        self._clear_turn_llm_prefetch()
        self._extract_all_fields_from_reply(caller_text, question=question or "")
        if not self._manual_category:
            try:
                self._maybe_reclassify_main()
            except MainCategorySwitched as sw:
                self._debug_print("observe_main_switched", {"old": sw.old, "new": sw.new})
            if self.case.main_category == "火警":
                self._refresh_fire_subtype_from_bert()
            if self.case.main_category == "災害":
                self._refresh_disaster_subtype_from_bert()
            if self.case.main_category in ("緊急救援", "其他案類"):
                self._refresh_hard_subcategory_only()
            try:
                self._maybe_reclassify_sub()
            except SubCategorySwitched as sw:
                self._debug_print("observe_sub_switched", {"old": sw.old, "new": sw.new})
        if self.case.main_category == "火警":
            from fire_level_119 import raise_fire_level

            with self._case_lock:
                raise_fire_level(self.case)
        self._extracted_caller_count = len(self._iter_caller_qa_pairs())
        self._notify_case_update()

    def _backfill_fields_from_transcript(self) -> None:
        """
        用目前的案類把整通報案人講過的話再抽一次，只補還空著的欄位（手動換案類後用）。
        一次最多讀 600 字，較長時切段，各段同時送出。
        """
        if self._llm is None:
            return
        category = self._fields_category()
        kwargs: Dict[str, Any] = {"main_category": category, "call_type": self.case.call_type}
        if self.case.main_category == "火警":
            kwargs["fire_tab"] = self.case.fire_tab
        if category in ("救護", "緊急救援"):
            kwargs["sub_category"] = self.case.sub_category
        limit = self._llm._MAX_TEXT_CHARS
        chunks: List[str] = []
        for _question, text in self._iter_caller_qa_pairs():
            if chunks and len(chunks[-1]) + 1 + len(text) <= limit:
                chunks[-1] += "\n" + text
            else:
                chunks.append(text[:limit])
        if not chunks:
            return
        from concurrent.futures import ThreadPoolExecutor

        def run(chunk: str) -> Dict[str, Any]:
            try:
                return self._llm.extract_general_fields(chunk, **kwargs) or {}
            except Exception as e:  # noqa: BLE001
                self._debug_print("manual_backfill_error", e)
                return {}

        with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
            results = list(pool.map(run, chunks))
        for extracted in results:
            with self._case_lock:
                self._apply_extracted_fields({
                    k: v for k, v in extracted.items() if not self.case.is_field_filled(k)
                })
        self._debug_print("manual_backfill", {"category": category, "chunks": len(chunks)})

    def refresh_manually(self) -> None:
        """受理員手動啟動 AI 更新、沒換案類：用目前的案類把整通報案人的話再抽一次，只補空欄位。
        不鎖定案類（之後人工對話仍照常自動改判）。案情摘要由呼叫端重算。"""
        self._clear_turn_llm_prefetch()
        self._backfill_fields_from_transcript()
        if self.case.main_category == "火警":
            from fire_level_119 import raise_fire_level

            with self._case_lock:
                raise_fire_level(self.case)
        self._notify_case_update()

    def set_category_manually(self, main: str, sub: Optional[str]) -> None:
        """
        受理員手動換案類（通話處理完或人工接手後發現 AI 判錯）：
        - 換主案類：舊主案類專屬欄位清掉、同名欄位保留（同自動改判 _migrate_case_for_main_switch）
        - 換次案類：照自動改判的做法清舊專屬欄、LLM 把已填內容搬到新次案類的欄位
        - 再用新案類把整通話抽一次，只補空欄位
        之後這通不再自動改判案類。案情摘要由呼叫端重算。
        """
        self._manual_category = True
        self._clear_turn_llm_prefetch()
        old_main = self.case.main_category
        if main != old_main:
            self._migrate_case_for_main_switch(old_main, main)
            with self._case_lock:
                self.case.main_category = main
                self.case.main_conf = 1.0
        if sub and sub != self.case.sub_category:
            if main in ("救護", "火警", "緊急救援"):
                self._switch_subcategory(self.case.sub_category, sub, 1.0, source="manual")
            else:
                with self._case_lock:
                    self.case.sub_category = sub
                    self.case.sub_conf = 1.0
                    self.case.suspected_sub_category = None
        elif main != old_main and main == "火警":
            # 沒指定次案類的火警：照原話跑一次次案類判斷，定出垂片
            self._refresh_fire_subtype_from_bert()
        self._backfill_fields_from_transcript()
        if self.case.main_category == "火警":
            from fire_level_119 import raise_fire_level

            with self._case_lock:
                raise_fire_level(self.case)
        self._emit_classification(
            main=self.case.main_category,
            main_conf=self.case.main_conf,
            sub=self.case.sub_category,
            sub_conf=self.case.sub_conf,
            sub_source="manual",
        )
        self._notify_case_update()

    # ── 主流程 ────────────────────────────────────────────────────────────────

    def run(self) -> None:
        """
        SOP 主流程入口。在工作執行緒中呼叫。
        異常時推送 error 事件，始終推送 stopped 事件。
        """
        try:
            self._run_main_flow()
        except FlowAbortedError:
            self._set_stage("manual_end")
            with self._case_lock:
                self.case.result = "manual_end"
            self._say("流程已由操作員結束，本次通話終止。")
            self._notify_case_update()
            self._emit({"type": "stopped", "result": "manual_end"})
        except TransferToHumanError as e:
            self._bridged = True
            result = getattr(e, "result", None) or "human_transfer"
            if result not in ("ohca_transfer", "human_transfer"):
                result = "human_transfer"
            self._set_stage(result)
            with self._case_lock:
                self.case.result = result
            self._notify_case_update()
            self._emit({"type": "stopped", "result": result})
        except Exception as e:
            tb = traceback.format_exc()
            self._debug_print("run_error", tb)
            self._emit({"type": "error", "message": str(e)})
            with self._case_lock:
                self.case.result = "error"
            self._emit({"type": "stopped", "result": "error"})

    _INCOMING_ADDRESS_FIELDS = (
        "address",
        "address_confirmed",
        "location_type",
        "address_district",
        "address_road",
        "address_number",
        "intersection_road1",
        "intersection_road2",
        "highway_name",
        "highway_direction",
        "highway_kilometer",
        "address_validation_status",
        "jurisdiction_office",
        "address_error_reason",
        "address_suspect_error",
    )

    def _incoming_address_snapshot(self) -> Optional[Dict[str, Any]]:
        """市話核對完成前，記下地址欄位，供本輪抽取結束後還原。"""
        if not self._incoming_address_pending:
            return None
        snapshot = {
            name: getattr(self.case, name, None)
            for name in self._INCOMING_ADDRESS_FIELDS
        }
        snapshot["__district_guess"] = self._district_guess
        snapshot["__district_guess_score"] = self._district_guess_score
        snapshot["__district_guess_sampled"] = self._district_guess_sampled
        return snapshot

    def _restore_incoming_address(self, snapshot: Optional[Dict[str, Any]]) -> None:
        if not snapshot or not self._incoming_address_pending:
            return
        with self._case_lock:
            for name, value in snapshot.items():
                if name.startswith("__"):
                    continue
                setattr(self.case, name, value)
        self._district_guess = snapshot["__district_guess"]
        self._district_guess_score = snapshot["__district_guess_score"]
        self._district_guess_sampled = snapshot["__district_guess_sampled"]

    def _load_incoming_caller(self) -> None:
        """通話開始取來電號碼與地址。取號失敗或空號不寫地址槽。"""
        try:
            data = fetch_incoming_caller() or {}
        except Exception as exc:
            self._debug_print("incoming_caller_error", exc)
            return
        if not isinstance(data, dict):
            return
        phone = data.get("phone")
        address = str(data.get("address") or "").strip()
        kind = classify_incoming_line(phone)
        self._incoming_line_type = kind
        self._debug_print("incoming_caller", {
            "phone": phone, "kind": kind, "address": address,
        })
        if kind == "mobile":
            district = extract_address_district(address)
            if not district:
                return
            with self._case_lock:
                self.case.address = district
                self.case.address_district = district
            self._mobile_district_prefill = True
            self._notify_case_update()
            return
        if kind != "landline" or not is_usable_address(address):
            return
        with self._case_lock:
            self.case.address = address
        self._fill_components_from_address()
        self._incoming_address_pending = True
        self._notify_case_update()

    def _confirm_incoming_landline_address(self) -> bool:
        """市話把地址詢問改成核對。同意回 True；否則清掉預填並改問正確地址。"""
        current = self.case.display_address()
        question = f"請問是{current}這個地址嗎？"
        self._arm_confirm_llm(question, current, with_address_true=False)
        try:
            answer = self._ask_address_and_extract(question)
            confirmed = parse_yes_no_for_question(question, answer)
            if confirmed is None and self._llm is not None:
                try:
                    result = self._prefetched_confirmation(
                        question=question,
                        caller_text=answer,
                        current_address=current,
                    )
                    if result.get("confirmed") is not None:
                        confirmed = result.get("confirmed")
                except Exception as exc:
                    self._debug_print("incoming_address_confirm_error", exc)
            if confirmed is True:
                return True
        finally:
            self._clear_turn_llm_prefetch()

        self._incoming_address_pending = False
        self._reset_location_for_correction()
        self._notify_case_update()
        reply = self._ask_address_and_extract("那麻煩告訴我正確的地址")
        self._clear_unusable_address()
        if not is_usable_address(self.case.address):
            self._try_extract_address(reply)
            self._clear_unusable_address()
        self._normalize_location_fields()
        if self._merge_lane_into_road(reply):
            self._rebuild_street_address()
        self._record_address_candidate(self.case.address, source="caller_stated")
        self._notify_case_update()
        return False

    def _run_main_flow(self) -> None:
        # ── 第0輪：問第一個通用問題（三句開場白隨機擇一）──────────────────────
        self._load_incoming_caller()
        self._set_stage("initial")
        first_q = random.choice([
            "119 您好，請問是火災，還是救護",
            "119 您好，請問是需要消防車，還是救護車",
            # "119 您好，請問是要報火災，還是有人身體不舒服",
        ])
        first_input = self._ask_and_extract(first_q)

        if self._is_report_back(first_input):
            with self._case_lock:
                self.case.main_category = "回報"
                self.case.main_conf = 1.0
                # 回報不照報案人的話抽地址（原因見 _extract_all_fields_from_reply），
                # 第一句話、來電號碼預填已經寫進去的地址也清掉，等對上案件再填案件地址
                for name in self._INCOMING_ADDRESS_FIELDS:
                    setattr(self.case, name, False if name == "address_suspect_error" else None)
                self.case.caller_address = None
            self._incoming_address_pending = False
            # 首輪輸入發生在分類確立前；案類尚未對上，只補抽通用欄位。
            self._extract_all_fields_from_reply(first_input, question=first_q)
            self._emit_classification(
                main="回報", main_conf=1.0, sub=None, sub_conf=None,
            )
            self._notify_case_update()
            self._set_stage("main_classified")
            self._run_回報()
            return

        # ── 主分類 ────────────────────────────────────────────────────────────
        self._set_stage("main_classifying")
        # 講到檢舉、投訴、陳情就直接判檢舉投訴，不等主案類模型（使用者 11/25 決定）
        complaint_kw = has_complaint_keyword(first_input)
        if complaint_kw:
            self._debug_print("main_complaint_keyword", complaint_kw)
            main_cat, main_conf, main_margin = COMPLAINT_MAIN, 1.0, 1.0
        else:
            main_cat, main_conf, main_margin = self._do_main_classify(first_input)

        # 主類別模稜兩可（信心 < 門檻 或 top1−top2 < 門檻）→ 追問釐清火災/救護。
        # 開場只問「火災還是救護」，報案人可能一句話含糊帶過（例：「有東西燒起來
        # 有人受傷」火警/救護難分）；此時多問一句，避免一開始就走錯整條 SOP。
        _MAIN_REASK_Q = "不好意思，請問現場是發生火災，還是有人身體不適或受傷需要救護？"
        # 第一句話已經明確是火警（例如「這邊火燒車」）→ 主案類模型沒把握也不追問，直接當火警。
        # 用其他案類追問同一個判斷（救護優先）：同時講到有人受傷時結果會是救護，照樣追問。
        if (
            (main_conf is None or main_conf < MAIN_CONF_THRESHOLD
             or main_margin is None or main_margin < MAIN_MARGIN_THRESHOLD)
            and self._route_other_from_clarify("") == "火警"
        ):
            self._debug_print(
                "main_fire_keyword_without_reask",
                {"bert": main_cat, "conf": main_conf, "margin": main_margin},
            )
            main_cat, main_conf, main_margin = "火警", 1.0, 1.0
        _main_reask = 0
        while (
            _main_reask < MAX_MAIN_REASK
            and (
                main_conf is None or main_conf < MAIN_CONF_THRESHOLD
                or main_margin is None or main_margin < MAIN_MARGIN_THRESHOLD
            )
        ):
            reask_answer = self._ask_and_extract(_MAIN_REASK_Q)
            _main_reask += 1
            complaint_kw = has_complaint_keyword(reask_answer)
            if complaint_kw:
                self._debug_print("main_complaint_keyword", complaint_kw)
                main_cat, main_conf, main_margin = COMPLAINT_MAIN, 1.0, 1.0
                break
            main_cat, main_conf, main_margin = self._do_main_classify(
                self.case.full_caller_text()
            )

        # E1：BERT 把明確救護案（吞藥自殺、車禍、明確病徵…）誤送「其他案類」時，
        #     以高貼合關鍵詞強制轉回救護；治安模糊的打架不在此列（交由 E2 追問）。
        #     見 dc0f910e（吞很多安眠藥自殺→其他案類）。
        #     緊急救援也納入：BERT 常把「有人上吊」誤送緊急救援、細類空白（見 9/10
        #     上吊×2），此時只認明確自傷類才搶回救護。
        if main_cat in ("其他案類", "緊急救援"):
            kw_sub = self._rescue_override_subcategory(
                self.case.full_caller_text(), from_main=main_cat
            )
            if kw_sub is not None:
                self._debug_print(
                    "main_keyword_override",
                    {"from": main_cat, "to": "救護", "sub_hint": kw_sub},
                )
                main_cat, main_conf, main_margin = "救護", 1.0, 1.0

        with self._case_lock:
            self.case.main_category = main_cat
            self.case.main_conf     = main_conf
            if main_cat == COMPLAINT_MAIN:
                # 檢舉投訴的地址是被投訴的地點，不是來電市話的地址：預填的地址清掉，不拿來核對
                for name in self._INCOMING_ADDRESS_FIELDS:
                    setattr(self.case, name, False if name == "address_suspect_error" else None)
        if main_cat == COMPLAINT_MAIN:
            self._incoming_address_pending = False
        # 首輪輸入發生在主類別確立前；以目前類別 schema 補抽一次。
        self._extract_all_fields_from_reply(first_input, question=first_q)
        if main_cat == "火警":
            self._refresh_fire_subtype_from_bert()
        if main_cat == "災害":
            self._refresh_disaster_subtype_from_bert()
        show_sub = main_cat == "災害" or bool(self.case.suspected_sub_category)
        self._emit_classification(
            main=main_cat,
            main_conf=main_conf,
            sub=self.case.sub_category if show_sub else None,
            sub_conf=self.case.sub_conf if show_sub else None,
            sub_source=(
                "hard_rule" if self.case.suspected_sub_category
                else ("classifier" if show_sub and self.case.sub_category else None)
            ),
        )
        self._notify_case_update()
        self._set_stage("main_classified")

        # ── 按主類別派遣 handler；進細類前可切大類後重入 ─────────────────────
        if self.case.main_category in _SWITCHABLE_MAIN_CATS:
            self._run_main_handler_until_settled()
            return
        if self.case.main_category == COMPLAINT_MAIN:
            self._run_檢舉投訴()
            return

        # E2：其他案類轉出前先追問一次釐清，依『答案』改派救護/火警/緊急救援；
        #     仍無訊號才照原樣轉人工。見 e4298d36（鬥毆/持械被靜默轉出、未問清）。
        if main_cat == "其他案類" and self._clarify_other_category():
            return
        self._refresh_hard_subcategory_only()
        self._say(f"已記錄您的{main_cat}報案，請稍候，即將轉接專人為您服務。")
        with self._case_lock:
            self.case.result = "dispatched"
        self._set_stage("completed")
        self._emit({"type": "stopped", "result": "dispatched"})

    def _is_internal_report(self, text: str) -> bool:
        """局內回報入口已凍結，關鍵詞不再把通話送進 _run_局內回報。"""
        del text
        return False

    def _is_report_back(self, text: str) -> bool:
        """第一句出現回報就走民眾回報既有案件。只在開場那一輪呼叫。"""
        normalized = re.sub(r"\s+", "", text or "")
        return "回報" in normalized or "回报" in normalized

    def _append_report_content(self, text: str) -> None:
        piece = (text or "").strip()
        if not piece:
            return
        with self._case_lock:
            current = (self.case.report_content or "").strip()
            self.case.report_content = (
                f"{current}\n{piece}" if current else piece
            )

    def _apply_matched_report_case(self, matched: Dict[str, Any]) -> None:
        """
        寫入對上的案件，並把後續抽取收斂到該案類的槽位。
        matched 是案件查詢 API 回的一件案件；案類像「火警-查看案件」，用「-」後面的次案類對槽位。
        """
        category = str(matched.get("caseType") or "").strip() or None
        sub_category = category.split("-")[-1] if category else None
        parent = parent_main_for_subcategory(sub_category)
        with self._case_lock:
            self.case.report_case_time = str(matched.get("caseDT") or "")[11:16] or None
            self.case.report_case_address = matched.get("address") or None
            self.case.report_case_category = category
            # 回報的地址格填對上的案件地址（11/23 使用者決定）
            self.case.address = matched.get("address") or None
        self._fill_components_from_address(overwrite=True)
        self._refresh_location_type()
        self._report_parent_category = parent
        self._report_allowed_fields = (
            frozenset(sop_slots_for(sub_category)) if parent else None
        )
        for question, text in self._iter_caller_qa_pairs():
            self._extract_all_fields_from_reply(text, question=question)
        self._update_case_summary()
        self._notify_case_update()

    @staticmethod
    def _describe_report_case(case: Dict[str, Any]) -> str:
        """
        念給報案人聽的「時間、地址的案類」。
        - 時間：語音念不出「11:54」，改寫成「11月23號11點54分」；整點念「14點整」，不念「0分」（11/23 使用者決定）
        - 案類：「-」念成「的」（11/19 使用者決定）
        """
        time_text = ""
        try:
            dt = datetime.fromisoformat(str(case.get("caseDT") or ""))
            minute_text = f"{dt.minute}分" if dt.minute else "整"
            time_text = f"{dt.month}月{dt.day}號{dt.hour}點{minute_text}"
        except ValueError:
            pass
        category = str(case.get("caseType") or "").replace("-", "的")
        return f"{time_text}、{case.get('address') or ''}的{category}"

    def _lookup_report_case(self, caller_text: str) -> Dict[str, Any]:
        """
        讓 LLM 從報案人的話挑出查詢條件，再打案件查詢 API。
        挑不出條件、LLM 出錯或 API 連不上，都當成查不到（11/19 使用者同意）。
        """
        try:
            query = self._llm.extract_report_lookup(caller_text)
        except Exception as exc:
            self._debug_print("extract_report_lookup_error", exc)
            query = {}
        # 名單上有的代號由程式直接從原話找，找到就以它為準；
        # LLM 把它當成地址的那段也拿掉（原因見 find_listed_unit_code）
        listed_code = find_listed_unit_code(caller_text)
        if listed_code:
            query["code"] = listed_code
            address = (query.get("address") or "").replace(listed_code, "")
            if address:
                query["address"] = address
            else:
                query.pop("address", None)
        elif not query.get("code") and self.case.report_unit_code:
            # 這句沒講代號：用前面記下來的「回報單位代號」一起查
            query["code"] = self.case.report_unit_code
        self._debug_print("report_lookup_query", query)
        result = lookup_report_case(query) if query else None
        self._debug_print("report_lookup_result", result)
        return result or {"reason": "not_found"}

    def _pick_report_case(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """
        依查詢結果請報案人確認是哪一件，回傳確認的那件；確認不了就轉真人。
        - 找到 1 件：問「請問是…案件嗎?」，報案人沒說「是」就轉真人
        - 剛好 2 件：問「請問你說的是…案件，還是…案件?」，聽不出選哪件就轉真人
        - 3 件以上、查不到：轉真人
        ⚠️ 暫定：1 件說「不是」、3 件以上轉真人是使用者 11/19 定的暫時做法，之後流程會改。
        """
        self._set_stage("回報_confirm")
        reason = result.get("reason")
        if reason == "found" and result.get("case"):
            case = result["case"]
            question = f"請問是{self._describe_report_case(case)}案件嗎?"
            answer = self._ask_and_extract(question)
            if parse_yes_no_for_question(question, answer) is True:
                return case
            self._transfer_to_human("回報：報案人沒有確認查到的案件")
        candidates = result.get("candidates") or []
        if reason == "ambiguous" and len(candidates) == 2:
            question = (
                f"請問你說的是{self._describe_report_case(candidates[0])}案件，"
                f"還是{self._describe_report_case(candidates[1])}案件?"
            )
            answer = self._ask_and_extract(question)
            try:
                choice = self._llm.extract_report_choice(question, answer)
            except Exception as exc:
                self._debug_print("extract_report_choice_error", exc)
                choice = None
            if choice:
                return candidates[choice - 1]
            self._transfer_to_human("回報：聽不出報案人選哪一件")
        self._transfer_to_human(f"回報：查詢結果 {reason}、候選 {len(candidates)} 件")

    @staticmethod
    def _says_report_done(text: str) -> bool:
        """報案人有講「回報完畢」，而且前面不是「還沒、尚未、還未、沒有」這種否定。"""
        return bool(re.search(
            r"(?<!還沒)(?<!尚未)(?<!還未)(?<!沒有)(?<!沒)(?<!未)回報完畢",
            re.sub(r"\s+", "", text or ""),
        ))

    def _report_finished(self, question: str, answer: str) -> bool:
        """
        回報時判斷報案人是不是說完了（11/23 使用者決定）：
        - 講了「回報完畢」：直接算說完，不再確認
        - 沒講，但 LLM 判斷像是說完了：問「請問是否已回報完畢？」，回答「是」才算說完；
          不是或聽不出來就繼續問，這句的回答也記進回報內容（報案人可能接著補充）
        只認「回報完畢」四個字，是為了避免把客套話當成說完、提早結束。
        """
        if self._says_report_done(answer):
            return True
        try:
            maybe_finished = self._llm.extract_report_finished(question, answer)
        except Exception as exc:
            self._debug_print("extract_report_finished_error", exc)
            return False
        if not maybe_finished:
            return False
        confirm_question = "請問是否已回報完畢？"
        reply = self._ask_and_extract(confirm_question)
        confirmed = parse_yes_no_for_question(confirm_question, reply)
        # 回「是」算說完；直接回「回報完畢」也算（11/23 使用者決定）
        if confirmed is True or (confirmed is None and self._says_report_done(reply)):
            return True
        self._append_report_content(reply)
        return False

    def _run_回報(self) -> None:
        self._set_stage("回報_identify")
        caller_text = self._ask_and_extract(
            "請說出地址、案號、「車輛代號」、「帶隊官代號」或案類來確認案件。"
        )
        result = self._lookup_report_case(caller_text)
        if result.get("reason") == "not_found":
            # 查不到再請報案人補充一次，前後兩次講的話合起來再查（11/19 使用者決定）
            more_text = self._ask_and_extract(
                "未查詢到您提供資料所對應的案件，請您提供更多資訊"
            )
            caller_text = f"{caller_text}\n{more_text}"
            result = self._lookup_report_case(caller_text)
        self._apply_matched_report_case(self._pick_report_case(result))

        self._set_stage("回報_content")
        question = "請說出要回報的內容"
        answer = self._ask_and_extract(question)
        self._append_report_content(answer)

        # 「請您接著說」最多問 5 次；每次報案人回答後先看是不是說完了，說完了就不再問
        self._set_stage("回報_continue")
        for _ in range(5):
            if self._report_finished(question, answer):
                break
            question = "請您接著說"
            answer = self._ask_and_extract(question)
            self._append_report_content(answer)

        with self._case_lock:
            self.case.result = "report_back_recorded"
        self._update_case_summary()
        self._say("收到您的回報內容，謝謝.")
        self._set_stage("completed")
        self._notify_case_update()
        self._emit({"type": "stopped", "result": "report_back_recorded"})

    def _detect_report_request_type(self, text: str = "") -> Optional[str]:
        request_type = self.case.report_request_type
        if request_type in ("現場回報", "支援請求"):
            return request_type
        normalized = re.sub(r"\s+", "", text or "")
        if any(keyword in normalized for keyword in (
            "要車", "增派", "加派", "支援車", "支援车辆", "支援車輛",
        )):
            return "支援請求"
        if any(keyword in normalized for keyword in (
            "現場回報", "现场回报", "回報現場", "回报现场", "回報案情", "回报案情",
        )):
            return "現場回報"
        return None

    def _ask_internal_request_type(self, initial_text: str = "") -> str:
        request_type = self._detect_report_request_type(initial_text)
        while request_type is None:
            self._set_stage("局內回報_need")
            answer = self._ask_and_extract(
                "請問是要回報現場狀況，還是需要中心支援車輛？"
            )
            request_type = self._detect_report_request_type(answer)
        with self._case_lock:
            self.case.report_request_type = request_type
        self._notify_case_update()
        return request_type

    def _collect_internal_address(self) -> None:
        self._set_stage("局內回報_location")
        self._ask_address_and_extract("請先給我現場的完整地址。")
        while not is_usable_address(self.case.address):
            self._set_stage("局內回報_location_reask")
            self._ask_address_and_extract("目前地址資訊不足，請再提供現場的完整地址。")
        self._note_address_questions_finished()

    def _run_field_report(self) -> str:
        self._set_stage("局內回報_field_content")
        answer = self._ask_and_extract("請問要回報的內容（案情）是什麼？")
        if self._llm is None and answer.strip():
            with self._case_lock:
                self.case.field_report_content = answer.strip()
            self._notify_case_update()
        while not self._is_field_filled("field_report_content"):
            answer = self._ask_and_extract("請問要回報的內容（案情）是什麼？")
            if self._llm is None and answer.strip():
                with self._case_lock:
                    self.case.field_report_content = answer.strip()
                self._notify_case_update()
        self._say("收到，為您記錄。")
        return "report_recorded"

    def _run_support_request(self) -> str:
        while True:
            self._set_stage("局內回報_support_detail")
            self._ask_and_extract("現場需要什麼車？幾台？")
            while not (
                self._is_field_filled("support_vehicle_type")
                and self._is_field_filled("support_vehicle_count")
            ):
                self._ask_and_extract("現場需要什麼車？幾台？")

            vehicle_type = self.case.support_vehicle_type
            vehicle_count = self.case.support_vehicle_count
            with self._case_lock:
                self.case.support_request_confirmed = None

            self._set_stage("局內回報_support_confirm")
            confirm_answer = self._ask_and_extract(
                f"跟您確認，是否要 {vehicle_count} 台 {vehicle_type}嗎？"
            )
            confirmed = self.case.support_request_confirmed
            if confirmed is None:
                confirmed = parse_yes_no_for_question(
                    confirm_answer,
                    f"是否要 {vehicle_count} 台 {vehicle_type}",
                )
            if confirmed is True:
                with self._case_lock:
                    self.case.support_request_confirmed = True
                self._say(
                    f"好的，中心將為您派遣 {vehicle_count} 台 {vehicle_type}。"
                )
                self._notify_case_update()
                return "support_dispatched"
            if confirmed is False:
                with self._case_lock:
                    self.case.support_vehicle_type = None
                    self.case.support_vehicle_count = None
                    self.case.support_request_confirmed = False
                self._notify_case_update()
                continue
            self._say("抱歉，請明確告訴我以上車輛類型與數量是否正確。")

    def _clear_internal_task_fields(self) -> None:
        with self._case_lock:
            self.case.report_request_type = None
            self.case.field_report_content = None
            self.case.support_vehicle_type = None
            self.case.support_vehicle_count = None
            self.case.support_request_confirmed = None
            self.case.has_additional_request = None
            self.case.address = None
            self.case.address_confirmed = None
            self.case.location_type = None
            self.case.address_district = None
            self.case.address_road = None
            self.case.address_number = None
            self.case.intersection_road1 = None
            self.case.intersection_road2 = None
            self.case.highway_name = None
            self.case.highway_direction = None
            self.case.highway_kilometer = None

    def _run_局內回報(self) -> None:
        self._set_stage("局內回報_need")
        need_answer = self._ask_and_extract("長官您好，有什麼需要中心協助嗎？")
        last_result = "report_recorded"

        while True:
            request_type = self._ask_internal_request_type(need_answer)
            self._collect_internal_address()
            if request_type == "支援請求":
                last_result = self._run_support_request()
            else:
                last_result = self._run_field_report()

            with self._case_lock:
                previous_task = {
                    "report_request_type": self.case.report_request_type,
                    "field_report_content": self.case.field_report_content,
                    "support_vehicle_type": self.case.support_vehicle_type,
                    "support_vehicle_count": self.case.support_vehicle_count,
                    "support_request_confirmed": self.case.support_request_confirmed,
                    "address": self.case.address,
                    "address_confirmed": self.case.address_confirmed,
                    "location_type": self.case.location_type,
                    "address_district": self.case.address_district,
                    "intersection_road1": self.case.intersection_road1,
                    "intersection_road2": self.case.intersection_road2,
                    "highway_name": self.case.highway_name,
                    "highway_direction": self.case.highway_direction,
                    "highway_kilometer": self.case.highway_kilometer,
                }
            self._clear_internal_task_fields()
            self._set_stage("局內回報_more")
            more_answer = self._ask_and_extract("還有其他需要協助的嗎？")
            has_more = self.case.has_additional_request
            if has_more is None:
                has_more = parse_yes_no_for_question(
                    more_answer, "還有其他需要協助的嗎"
                )
            while has_more is None:
                with self._case_lock:
                    self.case.has_additional_request = None
                more_answer = self._ask_and_extract(
                    "請問是否還有其他需要中心協助的事項？"
                )
                has_more = self.case.has_additional_request
                if has_more is None:
                    has_more = parse_yes_no_for_question(
                        more_answer, "是否還有其他需要中心協助"
                    )
            if has_more is False:
                with self._case_lock:
                    for key, value in previous_task.items():
                        setattr(self.case, key, value)
                    self.case.has_additional_request = False
                    self.case.result = last_result
                self._update_case_summary()
                self._say("好的，已為您記錄，謝謝回報。")
                self._set_stage("completed")
                self._notify_case_update()
                self._emit({"type": "stopped", "result": last_result})
                return
            need_answer = more_answer
            if self._detect_report_request_type(need_answer) is None:
                self._set_stage("局內回報_need")
                need_answer = self._ask_and_extract("請問還需要中心協助什麼？")

    def _model_caller_text(self, caller_text: str) -> str:
        """全文拼接時丟掉問地址、重問地址的回復；單輪原文保持原樣。"""
        given = (caller_text or "").strip()
        full = (self.case.full_caller_text() or "").strip()
        if given == full:
            return (self.case.classifier_caller_text() or "").strip()
        return given

    def _caller_turn_count(self) -> int:
        return sum(
            1 for turn in (self.case.transcript or [])
            if turn.get("role") == "caller"
        )

    def _note_address_questions_finished(self) -> None:
        """地址提問結束。案情摘要要等下一輪報案人發言才進模型。"""
        self._address_done_caller_count = self._caller_turn_count()

    def _summary_for_classifier(self) -> str:
        """地址問完的下一輪起才讀取當前案情摘要；之前不進入模型。"""
        done = self._address_done_caller_count
        if done is None or self._caller_turn_count() <= done:
            return ""
        raw_summary = getattr(self.case, "case_summary", None)
        return "" if raw_summary is None else str(raw_summary).strip()

    def _classifier_input(self, caller_text: str) -> str:
        """進模型前把當前案情摘要接在報案人文字後面；摘要為空也讀取。"""
        caller = (caller_text or "").strip()
        return f"{caller}{self._summary_for_classifier()}"

    def _do_main_classify(self, text: str):
        """
        呼叫主分類器，回傳 (main_category, confidence, margin)。

        margin = 主類別 top1−top2 機率差；無 all_probs 時為 None。
        關鍵詞備援命中回傳 margin=1.0（確定），純預設回傳 0.0（不確定，將觸發追問）。
        """
        if self._main_clf is not None:
            try:
                # 主案類只看報案人講的話，不接案情摘要。
                # 摘要是照目前的主案類寫的（例如寫著「火警」），接進來會讓重新判斷時
                # 一直維持原本的主案類：報案人講「路樹倒塌、沒有東西在燒」還是判火警。
                model_text = self._model_caller_text(text)
                with timing_119.track("bert", "main_classify", in_size=len(model_text)):
                    result = self._main_clf.predict(model_text)
                main_probs = result.get("main_probs") or {}
                if main_probs:
                    ordered = sorted(main_probs.values(), reverse=True)
                    margin = (ordered[0] - ordered[1]) if len(ordered) >= 2 else 1.0
                else:
                    margin = None
                return result["main_category"], result["main_conf"], margin
            except Exception as e:
                self._debug_print("main_clf_error", e)
        # 無分類器時退回：依關鍵詞粗略判斷（較短/較泛的「救」須放在緊急救援之後）
        if any(kw in text for kw in ("火", "火災", "著火", "燒")):
            return "火警", 0.9, 1.0
        if any(
            kw in text
            for kw in (
                "緊急救援", "電梯", "受困", "瓦斯漏氣", "瓦斯外洩",
                "跳樓", "車禍救助",
            )
        ):
            return "緊急救援", 0.9, 1.0
        if any(kw in text for kw in ("救護", "救人", "救", "急救", "昏倒", "受傷", "病")):
            return "救護", 0.9, 1.0
        return "救護", 0.5, 0.0  # 預設（不確定）

    def _run_main_handler_until_settled(self) -> None:
        """跑目前主案類的流程；流程中改判別的主案類，就從新主案類的流程重新開始。"""
        while True:
            try:
                self._dispatch_main_handler(self.case.main_category)
                break
            except MainCategorySwitched as sw:
                self._debug_print(
                    "main_switched_restart",
                    {"old": sw.old, "new": sw.new},
                )
                continue

    def _dispatch_main_handler(self, main_cat: Optional[str]) -> None:
        if main_cat == "救護":
            self._run_救護()
        elif main_cat == "火警":
            self._run_火警()
        elif main_cat == "緊急救援":
            self._run_緊急救援()
        elif main_cat == "災害":
            self._run_災害()

    def _dispatch_line_for_main(self) -> str:
        cat = self.case.main_category or "救護"
        return _DISPATCH_LINE_BY_MAIN.get(cat, _DISPATCH_LINE_BY_MAIN["救護"])

    def _should_skip_address_flow(self) -> bool:
        # 地址那輪整輪問完過（不論成功或失敗）就不再問。改主案類後重問也會遇到同樣問題，
        # 失敗時已標「地址未確認」，直接交給受理員處理（使用者 11/18 決定）。
        # 問地址問到一半被改主案類時，這個標記不會設，新案類仍會照常問地址。
        return self._address_locked

    def _exclusive_fields_for_main(self, main_cat: Optional[str]) -> frozenset:
        if main_cat == "救護":
            return RESCUE_EXCLUSIVE_FIELDS
        if main_cat == "火警":
            return FIRE_EXCLUSIVE_FIELDS
        if main_cat == "災害":
            return DISASTER_EXCLUSIVE_FIELDS | DISASTER_SHARED_FIELDS
        if main_cat == "緊急救援":
            return EMERGENCY_EXCLUSIVE_FIELDS | EMERGENCY_SHARED_FIELDS
        if main_cat == COMPLAINT_MAIN:
            return COMPLAINT_FIELDS
        return frozenset()

    def _migrate_case_for_main_switch(self, old_cat: Optional[str], new_cat: str) -> None:
        """切大類：同名欄保留，舊類專屬清空，次類作廢。"""
        exclusive_old = self._exclusive_fields_for_main(old_cat)
        exclusive_new = self._exclusive_fields_for_main(new_cat)
        to_clear = exclusive_old - exclusive_new
        with self._case_lock:
            for field in to_clear:
                if hasattr(self.case, field):
                    setattr(self.case, field, None)
            self.case.sub_category = None
            self.case.sub_conf = None
            self.case.suspected_sub_category = None
            if new_cat != "火警":
                self.case.fire_tab = None
            # 火警的派遣等級存在 level，報案人每講一輪就可能往上升；
            # 改判成別的大類時歸 0，不然會把火警的等級帶給新的大類。
            # （救護的等級是輸出時依傷病患人數重算，不受影響）
            if old_cat == "火警":
                self.case.level = 0

    def _apply_main_switch(self, old_cat: Optional[str], new_cat: str, new_conf: Optional[float]) -> None:
        self._migrate_case_for_main_switch(old_cat, new_cat)
        with self._case_lock:
            self.case.main_category = new_cat
            self.case.main_conf = new_conf
        for question, text in self._iter_caller_qa_pairs():
            self._extract_all_fields_from_reply(text, question=question)
        if new_cat == "火警":
            self._refresh_fire_subtype_from_bert()
        if new_cat == "災害":
            self._refresh_disaster_subtype_from_bert()
        show_sub = new_cat == "災害" or bool(self.case.suspected_sub_category)
        self._emit_classification(
            main=new_cat,
            main_conf=new_conf,
            sub=self.case.sub_category if show_sub else None,
            sub_conf=self.case.sub_conf if show_sub else None,
            sub_source=(
                "hard_rule" if self.case.suspected_sub_category
                else ("classifier" if show_sub and self.case.sub_category else None)
            ),
        )
        self._notify_case_update()

    def _maybe_reclassify_main(self) -> None:
        """進細類前每輪用全部報案人話重跑主分類；改變則遷移並拋 MainCategorySwitched。"""
        if not self._main_reclassify_enabled:
            return
        current = self.case.main_category
        text = (self.case.full_caller_text() or "").strip()
        if not text:
            return
        new_cat, new_conf, _margin = self._do_main_classify(text)
        if new_cat not in _SWITCHABLE_MAIN_CATS or new_cat == current:
            return
        if new_conf is None or new_conf < MAIN_CONF_THRESHOLD:
            return
        self._debug_print(
            "main_reclassify_switch",
            {"from": current, "to": new_cat, "conf": new_conf},
        )
        self._apply_main_switch(current, new_cat, new_conf)
        raise MainCategorySwitched(current, new_cat)

    def _rescue_override_subcategory(
        self, text: str, *, from_main: Optional[str] = None
    ) -> Optional[str]:
        """
        E1：文字命中「明確救護」高貼合關鍵詞時回傳其子類名，否則 None。

        治安模糊的子類（AMBIGUOUS_RESCUE_SUBCATS，如打架受傷）不在此直接轉救護，
        改交 E2 追問釐清後再定。

        from_main="緊急救援" 時額外收斂：只在明確自傷類（SELF_HARM_RESCUE_SUBCATS）
        或墜落傷才搶回救護，避免誤搶正牌緊急救援案。
        自傷類（含上吊）分類階段一律走救護；上吊需破門而轉緊急救援是下游 mid-flow 轉換，
        不在此判斷。唯墜落傷例外：受困/搆不到（FALL_TRAP_KW）於分類階段即屬緊急救援。
        """
        kw_cat, _, _ = match_rescue_subcategory(text)
        if kw_cat is None or kw_cat in AMBIGUOUS_RESCUE_SUBCATS:
            return None
        compact = "".join((text or "").split())
        # 墜落且受困/搆不到 → 分類階段即屬緊急救援，不搶回救護
        if kw_cat == "墜落傷" and any(k in compact for k in FALL_TRAP_KW):
            return None
        if from_main == "緊急救援" and kw_cat not in SELF_HARM_RESCUE_SUBCATS and kw_cat != "墜落傷":
            return None
        return kw_cat

    def _route_other_from_clarify(self, answer: str) -> Optional[str]:
        """
        E2：依追問答案 + 全對話文字判斷「其他案類」應改派的主類別。

        不重跑主 BERT（吞藥那通重問+重跑仍固執誤判）。改以關鍵詞判讀：
        救護 > 火警 > 緊急救援，皆無訊號則回 None（維持其他案類、轉人工）。
        救護優先，避免「沒有火但有人受傷」被火警關鍵詞誤命中。

        救護訊號用 _rescue_override_subcategory（排除治安模糊的打架受傷），加上明確
        傷病關鍵詞——所以「純打架、追問後仍無傷」不會被原文的「打起來」自動歸救護，
        唯有追問答案帶出受傷/被打傷才轉救護，符合「問清楚再決定」。
        """
        from sop_utils_119 import _has_unnegated_token

        text = self.case.full_caller_text()
        blob = f"{text}\n{answer or ''}"
        # 否定感知：避免「沒有人受傷」因含「受傷」被誤判成救護、「沒有火」被誤判火警。
        if (
            self._rescue_override_subcategory(blob) is not None
            or _has_unnegated_token(blob, OTHER_CLARIFY_INJURY_KW)
        ):
            return "救護"
        if _has_unnegated_token(blob, OTHER_CLARIFY_FIRE_KW):
            return "火警"
        if _has_unnegated_token(blob, OTHER_CLARIFY_EMERGENCY_KW):
            return "緊急救援"
        return None

    def _clarify_other_category(self) -> bool:
        """
        E2：其他案類靜默轉出前追問一次，依答案改派並跑完對應 SOP。

        回傳 True 表示已改派（已進入救護/火警/緊急救援流程）；
        False 表示仍屬其他案類，交回呼叫端照原樣轉人工。
        """
        self._set_stage("其他案類_clarify")
        # 第一句話已經明確是火警（例如「這邊有火燒車」「機車燒起來」）→ 不用追問，直接進火警。
        # 用的是同一個判斷（救護優先）：同時講到有人受傷時結果會是救護，照樣先追問。
        if self._route_other_from_clarify("") == "火警":
            self._debug_print("other_to_fire_without_asking", self.case.full_caller_text())
            new_cat, answer = "火警", None
        else:
            answer = self._ask_and_extract(
                "請問現場有沒有人受傷、身體不適，或是有火、有人受困需要救護或消防？"
            )
            new_cat = self._route_other_from_clarify(answer)
            if new_cat is None:
                return False

        with self._case_lock:
            self.case.main_category = new_cat
            self.case.main_conf     = 1.0
        # 之前講的話都是用「其他案類」的欄位抽的；改派後用新主案類的欄位把整通再抽一次
        for question, text in self._iter_caller_qa_pairs():
            self._extract_all_fields_from_reply(text, question=question)
        if new_cat == "火警":
            self._refresh_fire_subtype_from_bert()
        if new_cat == "災害":
            self._refresh_disaster_subtype_from_bert()
        show_sub = new_cat == "災害" or bool(self.case.suspected_sub_category)
        self._emit_classification(
            main=new_cat,
            main_conf=1.0,
            sub=self.case.sub_category if show_sub else None,
            sub_conf=self.case.sub_conf if show_sub else None,
            sub_source=(
                "hard_rule" if self.case.suspected_sub_category
                else ("classifier" if show_sub and self.case.sub_category else None)
            ),
        )
        self._notify_case_update()
        self._set_stage("main_classified")
        self._run_main_handler_until_settled()
        return True

    def _commit_hard_subcategory(self, label: str) -> None:
        """硬規則命中：次案類與疑似次案類寫成同一個名稱。火警在垂片未鎖到別張時一併寫代碼。"""
        from fire_tab_map_119 import (
            TAB_QUESTIONS,
            apply_bert_subtype_to_case,
            tab_for_subtype,
        )

        with self._case_lock:
            self.case.suspected_sub_category = label
            self.case.sub_category = label
            self.case.sub_conf = 1.0
            if self.case.main_category != "火警":
                return
            predicted = tab_for_subtype(label)
            locked = self.case.fire_tab in TAB_QUESTIONS
            if locked and predicted and predicted != self.case.fire_tab:
                return
            apply_bert_subtype_to_case(self.case, label, 1.0)
            self.case.suspected_sub_category = label
            self.case.sub_category = label
            self.case.sub_conf = 1.0

    def _refresh_hard_subcategory_only(self) -> None:
        """緊急救援、其他案類、檢舉投訴只跑硬規則，不叫子類 BERT。"""
        if self.case.main_category not in ("緊急救援", "其他案類", "檢舉投訴"):
            return
        # 跟分類器一樣不看問地址的回答，地址裡的字（例如「環河路」的河）才不會撞到關鍵字
        text = (self.case.classifier_caller_text() or "").strip()
        hard_cat, hard_kw = match_hard_subcategory(text, self.case.main_category or "")
        if hard_cat:
            # 細題進行中換成別的次案類要清舊欄並重跑題目，這裡先不改名稱。
            if (
                self._sub_reclassify_enabled
                and self.case.main_category == "緊急救援"
                and hard_cat != self.case.sub_category
            ):
                return
            self._commit_hard_subcategory(hard_cat)
            self._debug_print(
                "hard_subcategory_hit",
                {"main": self.case.main_category, "sub": hard_cat, "keyword": hard_kw},
            )
            self._emit_classification(
                main=self.case.main_category,
                main_conf=self.case.main_conf,
                sub=self.case.sub_category,
                sub_conf=self.case.sub_conf,
                sub_source="hard_rule",
            )
            self._notify_case_update()
            return
        if not self.case.suspected_sub_category:
            return
        with self._case_lock:
            self.case.suspected_sub_category = None
        self._emit_classification(
            main=self.case.main_category,
            main_conf=self.case.main_conf,
            sub=self.case.sub_category,
            sub_conf=self.case.sub_conf,
            sub_source=None,
        )
        self._notify_case_update()

    def _match_hard_subcategory_with_heritage(
        self, keyword_text: str, main_cat: str,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        先用報案人描述案情的話比對硬規則；沒命中、而且是火警、地址也確認成功時，
        再看報案人回答地址的話有沒有講到有名字的古蹟（例如只在地址講「鶯歌美術館」，
        後面只說「美術館燒起來」）。其他硬規則詞照舊不比對地址的回答。
        """
        hard_cat, hard_kw = match_hard_subcategory(keyword_text, main_cat)
        if hard_cat or main_cat != "火警" or not self.case.address_confirmed:
            return hard_cat, hard_kw
        address_answers = "\n".join(
            t.get("text") or ""
            for t in self.case.transcript
            if t.get("role") == "caller" and t.get("skip_classifier")
        )
        return match_named_heritage(address_answers)

    def _do_sub_classify(self, text: str, main_cat: str):
        """
        子類判定：指定清單的硬規則優先，救護再走高貼合關鍵詞，最後才是子分類器。

        Returns
        -------
        (sub_category, confidence, source, margin)
            source: "hard_rule" | "keyword" | "classifier" | None
            margin: top1−top2 機率差（分類器來源時），硬規則或關鍵詞命中為 1.0，
                    無結果為 None。用於偵測「兩類難分」的模稜兩可誤分。
        """
        # 硬規則、關鍵詞跟分類器一樣不看問地址的回答，地址裡的字（例如「豫溪街」的溪）才不會撞到關鍵字
        keyword_text = self._model_caller_text(text)
        hard_cat, hard_kw = self._match_hard_subcategory_with_heritage(keyword_text, main_cat)
        if hard_cat:
            self._debug_print(
                "hard_subcategory_hit",
                {"main": main_cat, "sub_category": hard_cat, "keyword": hard_kw},
            )
            return hard_cat, 1.0, "hard_rule", 1.0

        if main_cat == "救護":
            kw_cat, kw_conf, kw = match_rescue_subcategory(keyword_text)
            if kw_cat:
                self._debug_print(
                    "sub_keyword_hit",
                    {"sub_category": kw_cat, "keyword": kw, "conf": kw_conf},
                )
                return kw_cat, kw_conf, "keyword", 1.0

        if self._sub_clf is not None:
            try:
                model_text = self._classifier_input(self._model_caller_text(text))
                with timing_119.track("bert", f"sub_classify:{main_cat}", in_size=len(model_text)):
                    result = self._sub_clf.predict(model_text, main_cat)
                if result:
                    probs_map = getattr(result, "all_probs", None)
                    if probs_map:
                        ordered = sorted(probs_map.values(), reverse=True)
                        margin = (ordered[0] - ordered[1]) if len(ordered) >= 2 else 1.0
                    else:
                        margin = None  # 無機率分布時 margin 未知，交由呼叫端判斷
                    return result.final_label, result.classifier_conf, "classifier", margin
            except Exception as e:
                self._debug_print("sub_clf_error", e)
        return None, None, None, None

    def _refresh_fire_subtype_from_bert(self) -> None:
        """拼接全部報案人文字，BERT 次案類信心值 > 0.5 時填入垂片代碼。"""
        from fire_tab_map_119 import (
            FIRE_BERT_CONF_THRESHOLD,
            apply_bert_subtype_to_case,
        )

        if self.case.main_category != "火警":
            return
        text = (self.case.full_caller_text() or "").strip()
        if not text:
            return
        sub_cat, sub_conf, sub_source, sub_margin = self._do_sub_classify(text, "火警")
        if sub_source == "hard_rule" and sub_cat:
            self._commit_hard_subcategory(sub_cat)
            self._debug_print(
                "fire_bert_fill",
                {
                    "sub": self.case.sub_category,
                    "conf": self.case.sub_conf,
                    "tab": self.case.fire_tab,
                    "source": sub_source,
                },
            )
            self._emit_classification(
                main=self.case.main_category,
                main_conf=self.case.main_conf,
                sub=self.case.sub_category,
                sub_conf=self.case.sub_conf,
                sub_source="hard_rule",
            )
            self._notify_case_update()
            return
        if (
            not sub_cat
            or sub_conf is None
            or sub_conf <= FIRE_BERT_CONF_THRESHOLD
            or (sub_source == "classifier"
                and sub_margin is not None
                and sub_margin < FIRE_SUB_MARGIN_THRESHOLD)
        ):
            self._debug_print(
                "fire_bert_skip",
                {"sub": sub_cat, "conf": sub_conf, "margin": sub_margin,
                 "source": sub_source},
            )
            return
        with self._case_lock:
            self.case.suspected_sub_category = None
            apply_bert_subtype_to_case(self.case, sub_cat, sub_conf)
        self._debug_print(
            "fire_bert_fill",
            {
                "sub": self.case.sub_category,
                "conf": self.case.sub_conf,
                "tab": self.case.fire_tab,
                "source": sub_source,
            },
        )
        self._emit_classification(
            main=self.case.main_category,
            main_conf=self.case.main_conf,
            sub=self.case.sub_category,
            sub_conf=self.case.sub_conf,
            sub_source=sub_source,
        )
        self._notify_case_update()

    def _refresh_disaster_subtype_from_bert(self) -> None:
        """拼接全部報案人文字，信心值與 margin 夠才寫入災害子類。

        門檻跟火警填碼一樣。子類只記錄、並決定要不要問火花，不換題、不清欄。
        不夠有把握就維持原樣（判不出來的追問見 handlers/災害通用.py）。
        """
        from fire_tab_map_119 import FIRE_BERT_CONF_THRESHOLD

        if self.case.main_category != "災害":
            return
        text = (self.case.full_caller_text() or "").strip()
        if not text:
            return
        sub_cat, sub_conf, sub_source, sub_margin = self._do_sub_classify(text, "災害")
        if sub_source == "hard_rule" and sub_cat:
            self._commit_hard_subcategory(sub_cat)
            self._debug_print(
                "disaster_bert_fill",
                {"sub": sub_cat, "conf": self.case.sub_conf, "source": sub_source},
            )
            self._emit_classification(
                main=self.case.main_category,
                main_conf=self.case.main_conf,
                sub=self.case.sub_category,
                sub_conf=self.case.sub_conf,
                sub_source="hard_rule",
            )
            self._notify_case_update()
            return
        if (
            not sub_cat
            or sub_conf is None
            or sub_conf <= FIRE_BERT_CONF_THRESHOLD
            or (
                sub_source == "classifier"
                and sub_margin is not None
                and sub_margin < FIRE_SUB_MARGIN_THRESHOLD
            )
        ):
            self._debug_print(
                "disaster_bert_skip",
                {"sub": sub_cat, "conf": sub_conf, "margin": sub_margin,
                 "source": sub_source},
            )
            return
        with self._case_lock:
            self.case.suspected_sub_category = None
            self.case.sub_category = sub_cat
            self.case.sub_conf = sub_conf
        self._debug_print(
            "disaster_bert_fill",
            {"sub": sub_cat, "conf": sub_conf, "source": sub_source},
        )
        self._emit_classification(
            main=self.case.main_category,
            main_conf=self.case.main_conf,
            sub=sub_cat,
            sub_conf=sub_conf,
            sub_source=sub_source,
        )
        self._notify_case_update()

    def _maybe_reclassify_sub(self) -> Optional[tuple]:
        """
        子類鎖定後每輪重跑分類器。
        若本輪 P(新) > P(當前) 則切類並遷移 SOP。
        回傳 (old, new) 表示已切換；否則 None。
        """
        if not self._sub_reclassify_enabled:
            return None
        main_cat = self.case.main_category
        if main_cat == "緊急救援":
            return self._maybe_reclassify_emergency_sub()
        if main_cat not in ("救護", "火警"):
            return None
        current = self.case.sub_category
        from fire_tab_map_119 import (
            FIRE_BERT_CONF_THRESHOLD,
            TAB_QUESTIONS,
            apply_bert_subtype_to_case,
            is_between_building_and_minor,
            tab_for_subtype,
        )
        fire_tab_locked = (
            main_cat == "火警" and self.case.fire_tab in TAB_QUESTIONS
        )
        # 次案類決定垂片：次案類所屬的垂片跟目前垂片對不上（例如次案類是機車、垂片卻是 A），
        # 就走換垂片流程，換到次案類所屬的垂片，從新垂片的題目重新問（已回答的內容保留）。
        if fire_tab_locked and current:
            subtype_tab = tab_for_subtype(current)
            if subtype_tab and subtype_tab != self.case.fire_tab:
                self._debug_print(
                    "fire_subtype_tab_mismatch",
                    {"次案類": current, "次案類的垂片": subtype_tab, "目前垂片": self.case.fire_tab},
                )
                source = (
                    "hard_rule"
                    if self.case.suspected_sub_category == current
                    else "classifier"
                )
                self._switch_subcategory(
                    current, current, self.case.sub_conf or 1.0, source=source,
                )
                return (current, current)
        if not current and not fire_tab_locked:
            return None
        text = (self.case.full_caller_text() or "").strip()
        if text:
            # 跟分類器一樣不看問地址的回答，地址裡的字才不會撞到關鍵字
            hard_cat, _hard_kw = self._match_hard_subcategory_with_heritage(
                self._model_caller_text(text), main_cat,
            )
            if hard_cat:
                # 硬規則命中就不把次案類交給 BERT 改寫。
                if hard_cat != current:
                    self._commit_hard_subcategory(hard_cat)
                    self._switch_subcategory(
                        current, hard_cat, 1.0, source="hard_rule",
                    )
                    return (current, hard_cat)
                self._commit_hard_subcategory(hard_cat)
                return None
            if self.case.suspected_sub_category:
                with self._case_lock:
                    self.case.suspected_sub_category = None
        if self._sub_clf is None:
            return None
        if not text:
            return None

        try:
            model_text = self._classifier_input(self._model_caller_text(text))
            with timing_119.track("bert", f"sub_reclassify:{main_cat}", in_size=len(model_text)):
                result = self._sub_clf.predict(model_text, main_cat)
        except Exception as e:
            self._debug_print("sub_reclassify_error", e)
            return None
        if not result:
            return None

        all_probs = dict(getattr(result, "all_probs", None) or {})
        if not all_probs:
            return None

        new_label = max(all_probs, key=all_probs.get)
        # 建築物火警（A）和輕微火警（C）之間只看火煙狀況；BERT 想在 A、C 之間換就不採用
        if main_cat == "火警" and is_between_building_and_minor(
            self.case.fire_tab, tab_for_subtype(new_label),
        ):
            self._debug_print(
                "sub_reclassify_blocked_between_A_and_C",
                {"目前垂片": self.case.fire_tab, "BERT": new_label},
            )
            return None
        p_new = float(all_probs[new_label])
        # top1−top2 margin：火警靠此判斷是否「兩類難分」，難分則不填/不切
        _ordered = sorted(all_probs.values(), reverse=True)
        margin = (_ordered[0] - _ordered[1]) if len(_ordered) >= 2 else 1.0
        if not current:
            if p_new <= FIRE_BERT_CONF_THRESHOLD or margin < FIRE_SUB_MARGIN_THRESHOLD:
                self._debug_print(
                    "sub_reclassify_fire_below_threshold",
                    {"new": new_label, "p_new": p_new, "margin": margin},
                )
                return None
            predicted_tab = tab_for_subtype(new_label)
            if predicted_tab == self.case.fire_tab:
                with self._case_lock:
                    apply_bert_subtype_to_case(self.case, new_label, p_new)
                self._debug_print(
                    "fire_sub_initial_fill",
                    {
                        "sub": self.case.sub_category,
                        "conf": p_new,
                        "tab": self.case.fire_tab,
                    },
                )
                self._emit_classification(
                    main=self.case.main_category,
                    main_conf=self.case.main_conf,
                    sub=self.case.sub_category,
                    sub_conf=self.case.sub_conf,
                    sub_source="classifier",
                )
                self._notify_case_update()
                return None
            self._debug_print(
                "sub_reclassify_switch",
                {
                    "old": current,
                    "new": new_label,
                    "p_cur": 0.0,
                    "p_new": p_new,
                },
            )
            self._switch_subcategory(current, new_label, p_new)
            return (current, new_label)

        if current in all_probs:
            p_cur = float(all_probs[current])
        else:
            # 關鍵詞-only 子類不在 BERT 標籤中：全文仍命中則保留
            p_cur = 0.0
            if main_cat == "救護":
                kw_cat, _, _ = match_rescue_subcategory(text)
                if kw_cat == current:
                    self._debug_print(
                        "sub_reclassify_keep_keyword",
                        {"current": current, "top1": new_label, "p_new": p_new},
                    )
                    return None

        if new_label == current:
            return None
        if p_new <= p_cur:
            self._debug_print(
                "sub_reclassify_keep",
                {
                    "current": current,
                    "p_cur": p_cur,
                    "new": new_label,
                    "p_new": p_new,
                },
            )
            return None

        # 救護比照火警：模型要有把握（超過 0.5、比第二名多 0.15 以上）才換次案類。
        # 沒有這道門檻時，兩類分數接近就會每回答一句換一次（10/29 燙傷那通在燒燙傷、一般受傷之間來回換），
        # 每換一次就從新次案類的第一題重問、前一個次案類的答案也被清掉。
        if main_cat in ("火警", "救護"):
            if p_new <= FIRE_BERT_CONF_THRESHOLD or margin < FIRE_SUB_MARGIN_THRESHOLD:
                self._debug_print(
                    "sub_reclassify_fire_below_threshold",
                    {"new": new_label, "p_new": p_new, "margin": margin},
                )
                return None

        self._debug_print(
            "sub_reclassify_switch",
            {
                "old": current,
                "new": new_label,
                "p_cur": p_cur,
                "p_new": p_new,
            },
        )
        self._switch_subcategory(current, new_label, p_new)
        return (current, new_label)

    def _maybe_reclassify_emergency_sub(self) -> Optional[tuple]:
        """題目進行中重判緊急救援次案類。硬規則優先；分類器要比現在更有把握才換。"""
        from fire_tab_map_119 import FIRE_BERT_CONF_THRESHOLD

        current = self.case.sub_category
        text = (self.case.full_caller_text() or "").strip()
        if not text:
            return None
        # 跟分類器一樣不看問地址的回答，地址裡的字才不會撞到關鍵字
        hard_cat, _hard_kw = match_hard_subcategory(self._model_caller_text(text), "緊急救援")
        if hard_cat:
            if hard_cat != current:
                self._switch_subcategory(
                    current, hard_cat, 1.0, source="hard_rule",
                )
                return (current, hard_cat)
            self._commit_hard_subcategory(hard_cat)
            return None
        if self._sub_clf is None:
            return None
        try:
            model_text = self._classifier_input(self._model_caller_text(text))
            with timing_119.track("bert", "sub_reclassify:緊急救援", in_size=len(model_text)):
                result = self._sub_clf.predict(model_text, "緊急救援")
        except Exception as e:
            self._debug_print("sub_reclassify_error", e)
            return None
        if not result:
            return None
        all_probs = dict(getattr(result, "all_probs", None) or {})
        if not all_probs:
            return None
        new_label = max(all_probs, key=all_probs.get)
        if new_label == current:
            return None
        p_new = float(all_probs[new_label])
        ordered = sorted(all_probs.values(), reverse=True)
        margin = (ordered[0] - ordered[1]) if len(ordered) >= 2 else 1.0
        p_cur = float(all_probs[current]) if current in all_probs else 0.0
        if current and p_new <= p_cur:
            self._debug_print(
                "sub_reclassify_keep",
                {"current": current, "p_cur": p_cur, "new": new_label, "p_new": p_new},
            )
            return None
        if p_new <= EMERGENCY_BERT_CONF_THRESHOLD or margin < FIRE_SUB_MARGIN_THRESHOLD:
            self._debug_print(
                "sub_reclassify_emergency_below_threshold",
                {"new": new_label, "p_new": p_new, "margin": margin},
            )
            return None
        self._switch_subcategory(current, new_label, p_new, source="classifier")
        return (current, new_label)

    def _switch_subcategory(
        self,
        old_sub: Optional[str],
        new_sub: str,
        new_conf: float,
        *,
        source: str = "classifier",
    ) -> None:
        """清空舊專屬槽、LLM 遷移 SOP、更新 sub_category。"""
        from fire_tab_map_119 import (
            FIELD_LABELS_ZH,
            FIRE_IDENTITY_CODE_FIELDS,
            apply_bert_subtype_to_case,
            sop_slots_for_tab,
            tab_for_subtype,
        )

        main_cat = self.case.main_category
        if main_cat == "火警":
            old_slots = set(sop_slots_for_tab(self.case.fire_tab))
            new_tab = tab_for_subtype(new_sub)
            new_slots = list(sop_slots_for_tab(new_tab))
            slot_meanings = dict(FIELD_LABELS_ZH)
        elif main_cat == "緊急救援":
            from case_field_labels_119 import LABELS
            from emergency_tab_map_119 import emergency_slots_for

            old_slots = set(emergency_slots_for(old_sub))
            new_slots = list(emergency_slots_for(new_sub))
            slot_meanings = dict(LABELS)
        else:
            old_slots = set(sop_slots_for(old_sub))
            new_slots = list(sop_slots_for(new_sub))
            slot_meanings = dict(_RESCUE_SLOT_MEANINGS)

        snapshot: Dict[str, Any] = {}
        with self._case_lock:
            for field in set(old_slots) | set(new_slots):
                val = getattr(self.case, field, None)
                if val is not None:
                    snapshot[field] = val
            extra = self.case.filled_fields_for_summary()
            for key, val in extra.items():
                snapshot.setdefault(key, val)

            ambiguous = (old_slots & set(new_slots)) - SHARED_SEMANTIC_SLOTS
            exclusive_old = old_slots - set(new_slots)
            if main_cat == "火警":
                # 火警換垂片或換次案類時，只清次案類代碼；報案人已經回答過的內容全部保留、不重問。
                ambiguous &= FIRE_IDENTITY_CODE_FIELDS
                exclusive_old &= FIRE_IDENTITY_CODE_FIELDS
            elif main_cat == "緊急救援":
                from emergency_tab_map_119 import EMERGENCY_KEEP_SLOTS

                # 舊次案類專屬欄，以及這一輪抽進其他次案類的欄，都清掉。
                # 案情、報案身分、報案人位置、性別年齡、意識、呼吸留著。
                exclusive_old = (
                    EMERGENCY_EXCLUSIVE_FIELDS | set(old_slots)
                ) - set(new_slots) - set(EMERGENCY_KEEP_SLOTS)
                ambiguous = set()
            for field in exclusive_old | ambiguous:
                if hasattr(self.case, field):
                    setattr(self.case, field, None)

        remapped: Dict[str, Any] = {}
        if self._llm is not None and snapshot and new_slots:
            try:
                remapped = self._llm.remap_sop_fields_for_subcategory(
                    old_sub=old_sub,
                    new_sub=new_sub,
                    filled_fields=snapshot,
                    new_slots=new_slots,
                    slot_meanings=slot_meanings,
                ) or {}
            except Exception as e:
                self._debug_print("sop_remap_error", e)
                remapped = {}

        with self._case_lock:
            for field, val in remapped.items():
                if field not in new_slots or val is None:
                    continue
                # 火警、緊急救援：搬過來的答案只補空白欄位。
                if main_cat in ("火警", "緊急救援") and self.case.is_field_filled(field):
                    continue
                setattr(self.case, field, val)
            if main_cat == "火警":
                apply_bert_subtype_to_case(
                    self.case, new_sub, new_conf, allow_tab_switch=True,
                )
            else:
                self.case.sub_category = new_sub
                self.case.sub_conf = new_conf
            if source == "hard_rule":
                self.case.suspected_sub_category = new_sub
                self.case.sub_conf = 1.0
            else:
                self.case.suspected_sub_category = None

        self._debug_print(
            "sop_remap",
            {"old": old_sub, "new": new_sub, "remapped": remapped},
        )
        self._reextract_for_new_sub()
        self._emit_classification(
            main=self.case.main_category,
            main_conf=self.case.main_conf,
            sub=self.case.sub_category,
            sub_conf=self.case.sub_conf,
            sub_source=source,
        )
        self._notify_case_update()

    def _reextract_for_new_sub(self, *, sub_fields_only: bool = True) -> None:
        """
        救護、緊急救援每輪只抽目前次案類的欄位，次案類換了之後，換之前講過的話裡
        屬於新次案類的內容（例如還在急病時說「喝了巴拉刈」）就沒抽到。
        這裡用新次案類的欄位把整通報案人講過的話再抽一次，只補還空著的欄位。
        sub_fields_only=False 時連主案類共通的欄位也抽（從別的主案類改判過來時用）。
        抽取一次最多讀 600 字，整通較長時切成幾段分別抽。
        """
        category = self._fields_category()
        if self._llm is None or category not in ("救護", "緊急救援"):
            return
        limit = self._llm._MAX_TEXT_CHARS
        chunks: List[str] = []
        for text in self.case.caller_texts():
            if chunks and len(chunks[-1]) + 1 + len(text) <= limit:
                chunks[-1] += "\n" + text
            else:
                chunks.append(text)
        for chunk in chunks:
            try:
                extracted = self._llm.extract_general_fields(
                    chunk,
                    main_category=category,
                    call_type=self.case.call_type,
                    sub_category=self.case.sub_category,
                    sub_fields_only=sub_fields_only,
                )
            except Exception as e:
                self._debug_print("sub_reextract_error", e)
                continue
            with self._case_lock:
                self._apply_extracted_fields({
                    k: v for k, v in extracted.items() if not self.case.is_field_filled(k)
                })
        self._debug_print("sub_reextract", {"sub": self.case.sub_category, "chunks": len(chunks)})

    # ── 共用：地址詢問 + 覆頌確認 ─────────────────────────────────────────────

    def _set_address_validation(
        self,
        status: str,
        *,
        office_name: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        with self._case_lock:
            self.case.address_validation_status = status
            self.case.jurisdiction_office = office_name
            self.case.address_error_reason = reason
        self._notify_case_update()

    def _revert_unconfirmed_district_guess(self) -> None:
        """地址沒走完覆誦就失敗時，把音近猜出來的行政區還原成原文。

        猜測未經報案人確認，不能當成已知資訊留給派遣或接手的真人
        （「不分區」曾被猜成「瑞芳區」，兩地相距甚遠）。
        """
        guess = self._district_guess
        if not guess:
            return
        original, guessed = guess
        if not self._district_guess_sampled:
            self._district_guess_sampled = True
            record_fuzzy_match(
                KIND_DISTRICT,
                spoken=original,
                matched=guessed,
                outcome=OUTCOME_UNCONFIRMED,
                score=self._district_guess_score,
                location_type=self.case.location_type,
                session=getattr(self, "_session_tag", None),
            )
        with self._case_lock:
            for field in self._LOCATION_MAP_FIELDS:
                value = getattr(self.case, field, None)
                if isinstance(value, str) and guessed in value:
                    setattr(self.case, field, value.replace(guessed, original, 1))
        self._district_guess = None
        self._debug_print("district_guess_reverted", guess)

    def _best_candidate_address(self) -> Optional[str]:
        """候選中資訊最完整的地址。

        hint 導向補問會清掉該重問的元件；若補問沒問到（報案人答不出來、
        預算用盡），case.address 會停在殘缺狀態（「土城區要走路1段2號」
        被削成「土城區」）。失敗時要回到最完整的候選，別把已知資訊丟掉。
        """
        candidates = [
            item for item in self._address_candidates
            if is_usable_address(item.get("text"))
            and item.get("api_status") not in _API_REJECTED_REASONS
        ]
        if not candidates:
            return None

        def rank(item):
            text = item["text"]
            return (
                1 if item.get("api_status") == "valid" else 0,
                len(re.sub(r"\s+", "", text)),
            )

        best = max(candidates, key=rank)
        if best.get("api_status") == "valid":
            return best["text"]
        merged = self._merge_candidate_components(candidates)
        return merged or best["text"]

    def _merge_candidate_components(
        self, candidates: List[Dict[str, Any]]
    ) -> Optional[str]:
        """把同一地址散在各候選的元件併回來。

        hint 導向補問一次只重問一格，報案人補的段和先前的門牌號會落在
        不同候選（「板橋區吳鳳路90號」+「板橋區吳鳳路2段」），
        merge_address 兩個方向都會丟一邊，得按元件各取最完整。

        只在「區相同、路名互為前綴」時合併——報案人改報別的地址時
        硬合併會拼出不存在的門牌。
        """
        parsed = []
        for item in candidates:
            parts = extract_street_address_components(item["text"])
            if parts.get("address_district") and parts.get("address_road"):
                parsed.append(parts)
        if len(parsed) < 2:
            return None

        districts = {p["address_district"] for p in parsed}
        if len(districts) != 1:
            return None
        roads = sorted(
            {p["address_road"] for p in parsed}, key=len, reverse=True
        )
        longest_road = roads[0]
        if not all(longest_road.startswith(r) or r.startswith(longest_road)
                   for r in roads):
            return None

        numbers = [p["address_number"] for p in parsed if p.get("address_number")]
        if not numbers:
            return None
        return build_street_address(
            districts.pop(), longest_road, numbers[-1], existing=None
        )

    def _restore_best_candidate(self) -> None:
        """最終失敗前，把 address 換成資訊最完整的候選（若更完整）。

        若採用的候選是 addrCheck 驗證通過的，驗證狀態要跟著回到 valid——
        否則會出現「地址正確但標成查無」：09-02 那通最後還原成有效的
        61巷地址，狀態卻停在中途那次二十六11巷的 invalid。
        """
        best = self._best_candidate_address()
        if not best:
            return
        current = re.sub(r"\s+", "", self.case.address or "")
        if len(re.sub(r"\s+", "", best)) <= len(current):
            return
        self._debug_print("address_restore_best", {"from": self.case.address, "to": best})
        with self._case_lock:
            self.case.address = best
        self._fill_components_from_address()
        verified = any(
            item.get("api_status") == "valid" and item["text"] == best
            for item in self._address_candidates
        )
        if verified:
            self._set_address_validation("valid")

    def _address_failure_report(self, reason: str) -> str:
        """第五步：給受理員的回報字串。

        受理員接手時最需要知道「報案人到底講了什麼」，而不只是一句失敗原因，
        所以把累積的候選與最後一次 API 提示一起帶上。
        """
        parts = [reason or "地址無法確認"]
        spoken = [
            item["text"] for item in self._address_candidates
            if item.get("source") != "api_suggested"
        ]
        if spoken:
            parts.append("報案人講過：" + "、".join(spoken[:4]))
        last_hint = next(
            (
                item["api_hint"] for item in reversed(self._address_candidates)
                if item.get("api_hint")
            ),
            None,
        )
        if last_hint:
            parts.append("系統提示：" + last_hint)
        return "｜".join(parts)

    def _mark_address_failure(self, reason: str) -> None:
        """發佈地址錯誤標籤，並讓案件繼續後續流程。"""
        if self._pole_address:
            self._mark_pole_address()
            return
        self._revert_unconfirmed_district_guess()
        self._record_address_candidate(self.case.address, source="final")
        self._restore_best_candidate()
        reason = self._address_failure_report(reason)
        self._debug_print("address_failure", {
            "reason": reason,
            "candidates": self._address_candidates,
        })
        # 「API 查無」與「報案人沒明確確認」是兩件事，標籤要分開：
        # 2026-09-04 20:55 那通地址其實有效（API 回「地址有效：新北市三重區
        # 仁愛街283巷28號」），只是覆誦沒得到確認，卻被標成「地址搜尋失敗」，
        # 受理員會誤以為地址查不到。
        api_verified = self.case.address_validation_status == "valid"
        with self._case_lock:
            self.case.address_confirmed = False
            self.case.address_suspect_error = True
            self.case.address_error_reason = reason
            if not api_verified and self.case.address_validation_status not in {
                "invalid", "error"
            }:
                self.case.address_validation_status = "invalid"
            self.case.ImportantCase = important_case_level(self.case.ImportantTag, 1)
            self.case.ImportantTag = merge_important_tags(
                self.case.ImportantTag,
                ["地址未確認"] if api_verified else ["地址搜尋失敗"],
            )
        self._notify_case_update()

    def _confirm_address_text(self) -> str:
        """覆誦時要念的地址：對照地址只是「區＋名稱」（例如「新北市永和區福和橋」）跟地點重複就不念；
        是門牌，或裡面沒有找到的名稱（「八里療養院」對到「新北市八里區華富山33號」）就跟報案人講的地點
        一起念，報案人才聽得出有沒有找錯。「*號」不念。"""
        spoken = self.case.display_address()
        reference = self.case.address_reference
        if not reference:
            return spoken
        name = self._reference_name
        if is_street_address(reference) or not (name and name in reference):
            return f"{spoken}（{reference.replace('*號', '')}）"
        return spoken

    def _reset_location_for_correction(self) -> None:
        """清除舊地點，避免完整重報被 merge_address 保留為舊值。"""
        with self._case_lock:
            self.case.address = None
            self.case.address_confirmed = None
            self.case.location_type = None
            self.case.address_district = None
            self.case.intersection_road1 = None
            self.case.intersection_road2 = None
            self.case.highway_name = None
            self.case.highway_direction = None
            self.case.highway_kilometer = None
            self.case.address_validation_status = "pending"
            self.case.jurisdiction_office = None
            self.case.address_error_reason = None
            self.case.address_reference = None

    # ── 一般門牌地址：五步流程的輔助 ──────────────────────────────────────

    def _record_address_candidate(
        self,
        text: Optional[str],
        *,
        source: str,
        api_status: Optional[str] = None,
        api_hint: Optional[str] = None,
    ) -> None:
        """累積地址候選；重問不清空，最後失敗時整包交給受理員。

        09-02 事故：報案人第一次講的地址其實有效，被整段重報清掉後就回不來。
        """
        value = (text or "").strip()
        if not value:
            return
        for item in self._address_candidates:
            if item["text"] == value:
                if api_status:
                    item["api_status"] = api_status
                    item["api_hint"] = api_hint
                return
        self._address_candidates.append({
            "text": value,
            "source": source,
            "turn": len(self.case.transcript or []),
            "api_status": api_status,
            "api_hint": api_hint,
        })

    _ADDRESS_ASK_BUDGET = 10

    def _address_budget_left(self) -> int:
        return max(0, self._ADDRESS_ASK_BUDGET - self._address_asks_used)

    def _address_ask(self, question: str) -> Optional[str]:
        """地址流程專用提問；總預算用完回 None，讓流程收斂到第五步。"""
        if self._address_budget_left() <= 0:
            self._debug_print("address_ask_budget_exhausted", self._address_asks_used)
            return None
        self._address_asks_used += 1
        return self._ask_address_and_extract(question)

    def _fill_components_from_address(self, *, overwrite: bool = False) -> None:
        """用目前 address 補齊區/路/號元件。

        預設「已有值不動」——元件多半是逐輪累積來的，比事後從字串回推可靠。
        `overwrite=True` 用在地址被**整個換掉**之後（addrCheck 讀音修正、
        LLM 整段重判）：舊元件是舊地址的殘骸，留著會讓受理員看到不存在的
        路名，也可能被 _rebuild_street_address 拿去把地址組回錯的。
        """
        existing = extract_street_address_components(self.case.address or "")
        with self._case_lock:
            for key in (
                "address_district", "address_road", "address_number",
            ):
                if not existing.get(key):
                    continue
                if overwrite or not getattr(self.case, key, None):
                    setattr(self.case, key, existing[key])

    def _should_ask_floor(self) -> bool:
        """是否還要追問樓層。規則表在 address_hint_119.FLOOR_SUPPRESS_RULES。"""
        reason = floor_suppress_reason(self.case)
        if reason:
            self._debug_print("floor_suppressed", reason)
            return False
        return address_ask_should_include_floor(self.case.full_caller_text())

    def _confirm_district_guess(self) -> bool:
        """核對臺語音近猜出來的行政區；同輪多個修正合併成一次問。

        回 True 表示可以繼續（已確認或本來就沒猜）；False 表示報案人否認，
        猜測已還原、需要重新問區。
        """
        guess = self._district_guess
        if not guess:
            return True
        _original, guessed = guess
        road = self.case.address_road
        spoken = f"{guessed}{road}" if road else guessed
        self._set_stage("location_guess_confirm")
        answer = self._address_ask(f"我聽到的是{spoken}，對嗎？")

        def _sample(outcome: str) -> None:
            if self._district_guess_sampled:
                return
            self._district_guess_sampled = True
            record_fuzzy_match(
                KIND_DISTRICT,
                spoken=_original,
                matched=guessed,
                outcome=outcome,
                score=self._district_guess_score,
                location_type=self.case.location_type,
                session=getattr(self, "_session_tag", None),
            )

        if answer is None:
            _sample(OUTCOME_UNCONFIRMED)
            return True
        if parse_yes_no(answer) is False or is_uncertain_answer(answer):
            _sample(OUTCOME_DENIED)
            self._revert_unconfirmed_district_guess()
            with self._case_lock:
                self.case.address_district = None
            return False
        # 沒有明確否認就當確認（急案不宜為了措辭再耗一輪）。
        _sample(OUTCOME_CONFIRMED)
        self._district_guess = None
        return True

    def _ask_dropped_address_details(self) -> None:
        """原話裡有「之N」或樓層、地址裡卻沒有 → 回頭問一次。

        STT 把「200之1號8樓」拆成「兩百。號之18樓」，規則只撿得到門牌號，
        覆誦就唸成「200號」，得等報案人自己發現、自己更正——那是把校對
        工作丟給正在急著求救的人。這兩個 token 在原話裡看得到，掉了就該問。
        """
        if self._dropped_details_asked:
            return
        texts = self.case.caller_texts()
        if not texts:
            return
        missing_sub, missing_floor = dropped_address_details(
            texts[-1], self.case.address
        )
        if missing_floor and not self._should_ask_floor():
            missing_floor = False
        if not (missing_sub or missing_floor):
            return
        self._dropped_details_asked = True
        if missing_sub and missing_floor:
            question = "剛剛沒聽清楚，是幾號之幾？幾樓？"
        elif missing_sub:
            number = (self.case.address_number or "").replace("號", "")
            question = (
                f"{number}號之幾呢？" if number else "是幾號之幾呢？"
            )
        else:
            question = ASK_FLOOR
        self._set_stage("location_detail_reask")
        answer = self._address_ask(question)
        if answer is None:
            return
        self._normalize_location_fields()
        self._fill_components_from_address()
        self._merge_lane_into_road(answer)
        self._rebuild_street_address()
        if missing_sub:
            self._apply_confirmed_sub(answer)

    def _apply_confirmed_sub(self, answer: str) -> None:
        """把追問「之幾」得到的子號併回門牌，並把糊在樓層裡的子號切出來。

        2026-09-16 實測（fa9905db）：「51號之十二三樓」被抽成門牌「51號」、
        子號「之十二」掉了、樓層糊成「十二三樓」；追問「51號之幾」答「之十二」
        也沒被併回。此處用追問到的子號當**權威切點**：門牌補上「之十二」、樓層
        去掉子號前綴還原成「三樓」。保留中文數字（「十二」帶天然斷點，轉阿拉伯
        反而更難切；見使用者界線）。
        """
        m = re.search(
            r"[零〇一二三四五六七八九十百千兩\d]+", (answer or "").replace("之", "")
        )
        if not m:
            return
        subnum = m.group(0)          # 十二
        sub = f"之{subnum}"          # 之十二
        with self._case_lock:
            num = self.case.address_number or ""
            if not num or "之" in num:
                return
            self.case.address_number = f"{num}{sub}"
            addr = self.case.address or ""
            floor_m = re.search(
                r"(?:地下)?[零〇一二三四五六七八九十百千兩\d]+樓", addr
            )
            if floor_m and subnum in floor_m.group(0):
                # 樓層被糊成「十二三樓」→ 去掉子號前綴 → 「三樓」
                fixed = floor_m.group(0).replace(subnum, "", 1)
                addr = addr[:floor_m.start()] + fixed + addr[floor_m.end():]
            if num in addr and sub not in addr:
                addr = addr.replace(num, f"{num}{sub}", 1)
            self.case.address = addr

    def _narrowed_reask(self, fallback: str) -> str:
        """第二輪重問時，已經確定的元件就不要再問一次。

        2026-09-06 04:44 實測：報案人說「救護車在那個鶯歌」，區已經明確，
        再問一次「請問事發地址在哪裡？」等於要他從頭講。示警級案子的節奏
        禁不起這種空轉——直接問缺的那一項。
        """
        district = (self.case.address_district or "").strip()
        road = (self.case.address_road or "").strip()
        if district and not road:
            return f"{district}的哪一條路呢？"
        if district and road and not (self.case.address_number or "").strip():
            return f"{district}{road}幾號呢？"
        return fallback

    def _ask_missing_component(self, kind: str) -> bool:
        """補問單一元件；回傳是否問到。kind: district / road / number / floor。"""
        question = {
            "district": ASK_DISTRICT,
            "road": ASK_ROAD,
            "number": ASK_NUMBER,
            "floor": ASK_FLOOR,
        }[kind]
        field = {
            "district": "address_district",
            "road": "address_road",
            "number": "address_number",
        }.get(kind)
        self._set_stage(f"location_{kind}_reask")
        answer = self._address_ask(question)
        if answer is None:
            return bool(getattr(self.case, field, None)) if field else False
        self._normalize_location_fields()
        self._fill_components_from_address()
        self._merge_lane_into_road(answer)
        if field is None:
            return True
        if not getattr(self.case, field, None):
            # 單獨回答「土城區」時 address 不一定被更新，直接從本輪原話補抽。
            extractor = {
                "district": extract_address_district,
                "road": extract_address_road,
                "number": extract_address_number,
            }[kind]
            value = extractor(answer or "")
            if value:
                with self._case_lock:
                    setattr(self.case, field, value)
        return bool(getattr(self.case, field, None))

    def _adopt_normalized_address(self, hint: Optional[str]) -> None:
        """驗證通過時改採 addrCheck 回傳的標準地址（樓層接回去）。

        報案人講「南亞南路」，API 回 valid 並說明「已依讀音修正為南雅南路」——
        存報案人的口語原文會讓受理員看到錯的路名。API 的修正比本地
        map_street.json 安全：它有把握（「本轄同音路名僅此一條」）才修。
        """
        normalized = normalized_address_from_hint(hint, spoken=self.case.address)
        if not normalized or normalized == self.case.address:
            return
        if not is_usable_address(normalized):
            return
        self._debug_print("adopt_normalized_address", {
            "spoken": self.case.address, "normalized": normalized,
        })
        note = phonetic_correction_note(hint)
        with self._case_lock:
            self.case.address = normalized
            if note:
                self.case.address_corrected_note = note
        if note:
            self._debug_print("phonetic_correction", note)
        # 舊元件屬於修正前的地址（永鎮路），一定要換掉
        self._fill_components_from_address(overwrite=True)

    def _merge_lane_into_road(self, text: Optional[str]) -> bool:
        """報案人單獨補「一段」「31巷」時併進路名；回傳是否有變動。

        路名 regex 需要「X路」開頭，報案人補一句「還有31巷」「一段22號」
        時抽不到，段和巷弄就此消失——實測三通因此覆誦時唸成「國光路11號」
        「仁愛街28號」「明德路22號」，報案人連續否認或 API 回「未提及段別」。

        段要接在巷之前（「中央路三段61巷」），所以先併段再併巷。
        """
        road = self.case.address_road
        if not road:
            return False
        changed = False

        if not road_has_section(road):
            section = extract_road_section(text or "")
            # 段必須緊接路名，若路名已有巷弄就不能再插段進去
            if section and section not in road and not road_has_lane(road):
                road = f"{road}{section}"
                changed = True

        if not road_has_lane(road):
            lane = extract_lane_alley(text or "")
            if lane and lane not in road:
                road = f"{road}{lane}"
                changed = True
        elif not road_has_alley(road):
            # 路名已有巷、報案人單獨補「24弄」——弄一定接在巷後面。
            # 漏掉的代價是派到另一個真實存在的門牌，API 不會有警訊。
            alley = extract_alley_only(text or "")
            if alley and alley not in road:
                road = f"{road}{alley}"
                changed = True

        if not changed:
            return False
        self._debug_print("merge_into_road", {
            "from": self.case.address_road, "to": road,
        })
        with self._case_lock:
            self.case.address_road = road
        return True

    def _rebuild_street_address(self) -> Optional[str]:
        """由目前元件組回門牌地址（保留既有樓層與報案人講過的段/巷/弄）。"""
        # 路名開頭若重複了行政區（「中和區」＋「中和景平路」），先剝掉再組，
        # 並同步回欄位——否則 address 是「景平路」而 address_road 還是
        # 「中和景平路」，看板上兩個欄位對不起來。
        stripped = strip_district_prefix_from_road(
            self.case.address_road, self.case.address_district
        )
        if stripped and stripped != self.case.address_road:
            self._debug_print("strip_district_from_road", {
                "from": self.case.address_road, "to": stripped,
            })
            with self._case_lock:
                self.case.address_road = stripped
        if not has_complete_street_address(
            self.case.address_district,
            self.case.address_road,
            self.case.address_number,
        ):
            return None
        rebuilt = build_street_address(
            self.case.address_district,
            self.case.address_road,
            self.case.address_number,
            existing=self.case.address,
        )
        if rebuilt:
            with self._case_lock:
                self.case.address = rebuilt
        return rebuilt

    # 判斷字串裡有沒有樓層（含 B1 這類地下樓層）
    _FLOOR_IN_TEXT_RE = re.compile(
        r"(?:地下)?[零〇一二三四五六七八九十百千兩\d]+樓|[Bb][0-9]+"
    )

    _HINT_CLEAR_FIELDS = {
        # hint 類型 → 該重問而必須清掉的元件（其餘已驗證的元件一律保留）
        "nearby_numbers": ("address_number",),
        "need_number": ("address_number",),
        "need_section": ("address_road", "address_number"),
        "road_suggestions": ("address_road", "address_number"),
        "road_in_districts": ("address_district",),
        "road_unknown": ("address_road", "address_number"),
    }

    def _resolve_street_address(
        self, *, allow_reasks: bool
    ) -> tuple[bool, str, bool]:
        """一般門牌地址的第二～四步。

        第二步 缺什麼問什麼（模糊猜測先核對）
        第三步 addrCheck 驗證，失敗時用 hint 決定下一句問話，
               只清掉該重問的元件——不再整段推翻重來
        第四步 仍不成立就走引導式，逐級問到區→路→號
        """
        self._fill_components_from_address()

        # ── 第二步：補缺元件（模糊猜測先核對）────────────────────────────
        if allow_reasks:
            if not self._confirm_district_guess():
                self._ask_missing_component("district")
            for kind, field in (
                ("district", "address_district"),
                ("road", "address_road"),
                ("number", "address_number"),
            ):
                for _ in range(2):
                    if getattr(self.case, field, None):
                        break
                    if not self._ask_missing_component(kind):
                        continue

        for field, reason in (
            ("address_district", "地址缺少行政區"),
            ("address_road", "地址缺少道路"),
            ("address_number", "地址缺少門牌號"),
        ):
            if not getattr(self.case, field, None):
                # 補問已在上面做過，不必再讓外層整段清空重報。
                return False, reason, False

        rebuilt = self._rebuild_street_address()
        if not rebuilt:
            return False, "門牌地址資訊不完整", False
        self._record_address_candidate(rebuilt, source="component_merge")

        # ── 第三步：API 驗證 + hint 導向補問 ─────────────────────────────
        attempts = 3 if allow_reasks else 1
        last_reason = "地址驗測查無此地點"
        last_probe = None   # (送驗的地址, API reason)
        for attempt in range(attempts):
            self._set_stage("location_validating")
            # 用 query_jurisdiction（JurisdictionResult 已帶 hint 與 api_reason），
            # 資訊與 verify_address_detail 相同，但保持既有 mock / 呼叫點不變。
            result = query_jurisdiction(self.case.address or "", call_uuid=self._call_uuid)
            status, hint, api_reason = (
                result.valid, result.error, result.api_reason
            )
            self._record_address_candidate(
                self.case.address,
                source="component_merge",
                api_status=api_reason,
                api_hint=hint,
            )
            if status is True:
                self._adopt_normalized_address(hint)
                self._set_address_validation(
                    "valid", office_name=result.office_name
                )
                return True, "", False
            if status is None:
                self._set_address_validation(
                    "error", reason="地址驗測 API 無法使用"
                )
                # API 連不上（已隔 1 秒重查過）就算地址失敗，不請報案人重講，接著跑後面的流程
                return False, "地址驗測 API 無法使用", False

            last_reason = addrcheck_failure_reason(api_reason)
            self._set_address_validation("invalid", reason=last_reason)
            if not allow_reasks or attempt == attempts - 1:
                break

            # 第一次查無才啟用街路映射表重查——先拿報案人原話問 addrCheck，
            # 查得到就別讓表插手。map_street.json 是 vendor 用臺語音近生成的
            # （1707 個真實路名 × 平均 15 個變體），生成時沒排除「變體本身
            # 已是另一條真實路名」，實測 23 條會把講對的路改掉
            # （重陽路→三和路、中山北路→中正北路…）。
            if not self._street_mapping_enabled:
                before = self.case.address
                self._street_mapping_enabled = True
                self._normalize_location_fields()
                self._fill_components_from_address()
                self._rebuild_street_address()
                if self.case.address != before:
                    self._debug_print("street_mapping_after_miss", {
                        "before": before, "after": self.case.address,
                    })
                    continue

            # 送驗地址與失敗原因都沒變，表示上一輪的補問沒改變任何東西；
            # 再問同一句只會讓報案人覺得系統跳針（實測「這條路好像沒有12號欸」
            # 連問兩次）。直接進引導式。
            probe = (self.case.address, api_reason)
            if probe == last_probe:
                self._debug_print("hint_reask_no_progress", probe)
                break
            last_probe = probe

            advice = parse_address_hint(hint)
            self._last_hint_advice = advice
            self._debug_print(
                "hint_advice", {"kind": advice.kind, "hint": hint}
            )
            # 未提及段別：不採用 addrCheck 的「最接近」猜測，改以門牌存在性定段（B 流程）。
            if advice.kind == "section_ambiguous":
                if self._resolve_section_ambiguous(advice.resolved):
                    return True, "", False
                break  # 探段不成 → 交 LLM 整合／引導式
            spoken_number = self.case.address_number
            # 給相近路名讓報案人選時，路名會整個清掉，原本講的「2段」也跟著消失。
            # 先記下來，報案人選完路名沒講段時接回去。
            # 2026-11-10 實測（f8e351e3）：講「南南路2段15號」，選了「南雅南路」後
            # 送查變成「南雅南路15號」，查不到就從區開始重問。
            spoken_section = (
                extract_road_section(self.case.address_road or "")
                if advice.kind == "road_suggestions" else None
            )
            with self._case_lock:
                for field in self._HINT_CLEAR_FIELDS.get(advice.kind, ()):
                    setattr(self.case, field, None)
            self._set_stage("location_hint_reask")
            if self._address_ask(
                build_hint_question(advice, spoken_number=spoken_number)
            ) is None:
                break
            self._normalize_location_fields()
            self._fill_components_from_address()
            _recent = self.case.caller_texts()
            self._merge_lane_into_road(_recent[-1] if _recent else "")
            if spoken_section:
                # 這次自己講了段就以這次為準，路名沒有段才接回原本的段
                self._merge_lane_into_road(spoken_section)
            for kind, field in (
                ("district", "address_district"),
                ("road", "address_road"),
                ("number", "address_number"),
            ):
                if not getattr(self.case, field, None):
                    self._ask_missing_component(kind)
            if not self._rebuild_street_address():
                break

        # ── 第三步半：規則走不通時，讓 LLM 讀整段對話重新判讀 ──────────
        # 不佔提問預算（不問報案人），通過 addrCheck 才採用。
        if allow_reasks and self._consolidate_with_llm():
            return True, "", False

        # ── 第四步：引導式逐級 ──────────────────────────────────────────
        if (
            allow_reasks
            and self._address_budget_left() >= 4
            and self._guided_address_collect()
        ):
            self._set_stage("location_validating")
            result = query_jurisdiction(self.case.address or "", call_uuid=self._call_uuid)
            status, hint, api_reason = (
                result.valid, result.error, result.api_reason
            )
            self._record_address_candidate(
                self.case.address,
                source="guided",
                api_status=api_reason,
                api_hint=hint,
            )
            if status is True:
                self._set_address_validation(
                    "valid", office_name=result.office_name
                )
                return True, "", False
            if status is False:
                last_reason = addrcheck_failure_reason(api_reason)
                self._set_address_validation("invalid", reason=last_reason)

        return False, last_reason, False

    # hint 種類 → addrCheck 已認可的元件（不必重問）
    _HINT_CONFIRMS = {
        "nearby_numbers": ("address_district", "address_road"),  # 路對、只有門牌號不對
        "need_number": ("address_district", "address_road"),     # 路名已確認，缺號
        "need_section": ("address_district",),                   # 路對但缺段
    }

    def _resolve_section_ambiguous(self, suggested: Optional[str]) -> bool:
        """未提及段別：不盲信 addrCheck 的「最接近」，改以「哪個段真的有此門牌」判定。

        B 流程（2026-09-15 使用者定，暫定；見 memory address-section-resolution-choice）：
          1. 只查路名 → 取段清單（帶號查只回單一猜測、不列段）。
          2. 逐段查「路+段+號」→ 收集實際存在的段。
          3. 唯一 → 覆誦確認後採用；多段 → 問哪一段；零/取不到 → 回 False 交原流程。
        每段一次 addrCheck；段數不多、地點正確性優先。
        """
        if not suggested:
            return False
        district = (
            extract_address_district(suggested)
            or self.case.address_district
            or ""
        )
        comps = extract_street_address_components(suggested)
        number = comps.get("address_number") or self.case.address_number
        road = comps.get("address_road")
        if not (road and number):
            return False
        road_base = re.sub(r"[一二三四五六七八九十]+段$", "", road)  # 去段
        try:
            _st, road_hint, _r = verify_address_detail(
                f"{district}{road_base}", None, call_uuid=self._call_uuid
            )
        except Exception as exc:  # noqa: BLE001
            self._debug_print("section_road_probe_error", exc)
            return False
        adv = parse_address_hint(road_hint)
        if adv.kind != "need_section" or not adv.sections:
            return False
        valid: list = []
        for sec in adv.sections:
            cand = f"{district}{road_base}{sec}{number}"
            try:
                st, _h, _rr = verify_address_detail(cand, None, call_uuid=self._call_uuid)
            except Exception:  # noqa: BLE001
                continue
            if st is True:
                valid.append((sec, cand))
        self._debug_print("section_probe", {
            "road": f"{district}{road_base}", "number": number,
            "sections": adv.sections, "valid": [v[0] for v in valid],
        })
        if len(valid) == 1:
            sec, cand = valid[0]
            answer = self._address_ask(f"請問是{cand}嗎？")
            if answer is not None and parse_yes_no(answer) is True:
                self._adopt_section_address(cand)
                return True
            return False
        if len(valid) >= 2:
            opts = "、".join(sec for sec, _ in valid)
            answer = self._address_ask(f"{road_base}有分{opts}，請問是哪一段？")
            if not answer:
                return False
            picked = re.sub(r"\s+", "", answer)
            for sec, cand in valid:
                if sec in picked or sec.replace("段", "") in picked:
                    self._adopt_section_address(cand)
                    return True
            return False
        return False  # 0 段有此門牌：號可能錯，交回原流程

    def _adopt_section_address(self, addr: str) -> None:
        """採用經段別確認、addrCheck valid 的完整門牌。"""
        with self._case_lock:
            self.case.address = addr
            self.case.location_type = "address"
        self._fill_components_from_address()
        self._set_address_validation("valid")
        self._record_address_candidate(
            addr, source="section_resolved", api_status="valid",
        )

    def _consolidate_with_llm(self) -> bool:
        """讓 LLM 讀**整段對話**重新判讀地址；回傳是否採用了新地址。

        規則抽取只看單輪，分多次補述的巷弄、口誤更正、STT 音近錯字都接不住。
        離線評估 14 通真實通話：規則命中 5、LLM 命中 13——錯的那幾通全是
        「國光路11號（缺31巷）」「橫科路31號（缺351巷）」這類漏掉補述的。

        LLM 不直接定案：輸出一律送 addrCheck，通過才採用，之後還要覆誦確認。
        因此不依賴 `confidence`（實測 14 通全回 high，包含判錯那通）。
        只在規則路徑已經失敗時才叫，延遲只花在失敗案例上。
        """
        if self._llm is None:
            return False
        texts = self.case.caller_texts()
        if not texts:
            return False
        last_hint = next(
            (
                item["api_hint"] for item in reversed(self._address_candidates)
                if item.get("api_hint")
            ),
            None,
        )
        try:
            out = self._llm.consolidate_address(
                texts,
                current_address=self.case.address,
                api_hint=last_hint,
            )
        except Exception as exc:
            self._debug_print("consolidate_address_error", exc)
            return False

        address = (out or {}).get("address")
        if not is_usable_address(address) or address == self.case.address:
            return False

        self._set_stage("location_llm_consolidate")
        self._debug_print("consolidate_address", {
            "from": self.case.address, "to": address,
            "confidence": out.get("confidence"),
        })
        self._record_address_candidate(address, source="llm_consolidated")

        result = query_jurisdiction(address, call_uuid=self._call_uuid)
        self._record_address_candidate(
            address, source="llm_consolidated",
            api_status=result.api_reason, api_hint=result.error,
        )
        if result.valid is not True:
            # 沒通過就不採用，讓流程照原本的引導式走
            self._debug_print("consolidate_rejected", result.api_reason)
            return False

        with self._case_lock:
            self.case.address = address
        self._fill_components_from_address(overwrite=True)
        self._adopt_normalized_address(result.error)
        self._set_address_validation("valid", office_name=result.office_name)
        return True

    def _guided_address_collect(self) -> bool:
        """第四步：引導式逐級詢問。

        必問只有 區→路→號 三級；段/巷/弄不主動問，但報案人主動講的
        會由 extract_address_road 一併收進路名，不會被丟掉。

        **已被 addrCheck 認可的元件不重問**：API 回 `road_only`（路對、
        門牌號不對）時，區和路是確定的，整組清掉重問只會拖長通話——
        實測 03:12 那通報案人明確講了「板橋區大觀路一段」，卻被要求
        從「請問是哪一區」重來。
        """
        self._set_stage("location_guided")
        previous_address = self.case.address
        advice = self._last_hint_advice
        keep = set(self._HINT_CONFIRMS.get(getattr(advice, "kind", ""), ()))
        kept = {f: getattr(self.case, f) for f in keep if getattr(self.case, f)}
        if kept:
            self._debug_print("guided_keep_confirmed", kept)
        with self._case_lock:
            # address 也要清掉，否則 _fill_components_from_address 會立刻
            # 從舊地址把元件補回來，引導式等於沒作用。
            self.case.address = None
            for field in ("address_district", "address_road", "address_number"):
                if field not in kept:
                    setattr(self.case, field, None)

        if kept:
            # 已知的部分直接跳過，只問缺的
            answer = ""
        else:
            answer = self._address_ask(GUIDED_OPENING)
            if answer is None:
                self._restore_address(previous_address)
                return False
        self._normalize_location_fields()
        district = extract_address_district(answer or "")
        if district:
            with self._case_lock:
                self.case.address_district = district
        if not self._confirm_district_guess():
            self._ask_missing_component("district")

        for kind, field in (
            ("district", "address_district"),
            ("road", "address_road"),
            ("number", "address_number"),
        ):
            if not getattr(self.case, field, None):
                self._ask_missing_component(kind)
            # 路和號第一次沒問到，用同一句再問一次（區在開場已經問過一次，不再多問）。
            # 2026-11-18 實測（8f882587）：問「幾號」答「110巷」，只問一次就放棄這輪地址。
            if kind != "district" and not getattr(self.case, field, None):
                self._ask_missing_component(kind)
            if not getattr(self.case, field, None):
                self._restore_address(previous_address)
                return False

        if self._should_ask_floor() and not re.search(r"樓", self.case.address or ""):
            self._ask_missing_component("floor")
        if self._rebuild_street_address():
            return True
        self._restore_address(previous_address)
        return False

    def _restore_address(self, previous_address: Optional[str]) -> None:
        """引導式收集失敗時還原地址，別讓受理員接到一片空白。"""
        if self.case.address or not previous_address:
            return
        with self._case_lock:
            self.case.address = previous_address
        self._fill_components_from_address()

    def _probe_location_type(self) -> Optional[str]:
        """規則判不出型態時，讓 addrCheck 自己判是哪一層。

        不帶 type 查詢，API 會選層並在 hint 開頭寫明結果。實測學校類地標
        在 House 層全數查無、在自動層全數命中並直接回門牌：
            板橋國小  House → 查無「國小」      Auto → 文化路一段23號
            南山高中  House → 是否為南山路？    Auto → 中和區南山高中
        查無時退回 address，讓門牌流程的 hint 導向去處理。

        ⚠️ 純區名／縣市名不送——自動層會硬配地標（五股區→五股區公所、
        新北市→樹林區肉品市場）且回 valid。
        """
        address = self.case.address or ""
        if not is_usable_address(address) or is_bare_district_or_city(address):
            return None
        try:
            status, hint, api_reason = verify_address_detail(
                address, None, call_uuid=self._call_uuid
            )
        except Exception as exc:
            self._debug_print("probe_location_type_error", exc)
            return "address"
        if status is not True:
            # 查無：型態仍然定為 address，交給門牌流程的 hint 導向處理。
            # 寫回 case 是刻意的——下一輪 _refresh_location_type 就不會再
            # 探測一次，同一個地址不重複打 API。
            self._debug_print("probe_location_type_miss", api_reason)
            with self._case_lock:
                self.case.location_type = "address"
            return "address"
        layer = landmark_layer_from_hint(hint) or "address"
        self._debug_print("probe_location_type", {
            "address": address, "layer": layer, "hint": (hint or "")[:80],
        })
        with self._case_lock:
            self.case.location_type = layer
        # 已經查過一次，結果直接交給下游，不要再打一次 API
        self._probed_result = (status, hint, api_reason)
        return layer

    def _validate_landmark_like(
        self, location_type: str
    ) -> tuple[bool, str, bool]:
        """地標／捷運驗測（11/06 地址規則）。

        - 地標先查地標表（scripts/landmarks.xlsx），查到就用表上的名稱和地址，不打 addrCheck。
        - addrCheck 有找到（完全比對或用猜的）：地址保留報案人講的話，找到的地址記在對照地址，
          不另外問「是這裡嗎」，留到覆誦時一起確認。用猜的記在 _landmark_guess，覆誦被否認時
          由 _deny_landmark_guess 處理。
        - 查不到，或找到的是這通已被否認過的地標：記進無法判別表，請報案人提供最近的門牌地址。
        """
        error_reason = "地址驗測 API 無法使用"
        invalid_reason = (
            "地標不在資料表中" if location_type == "landmark"
            else "查無捷運車站"
        )
        self._set_stage("location_validating")
        self._normalize_location_fields()
        spoken = self.case.address or ""
        self._landmark_guess = None

        if location_type == "landmark":
            table_hit = lookup_landmark_table(spoken)
            if table_hit:
                name, table_address = table_hit
                self._debug_print("landmark_table_hit", {"spoken": spoken, "name": name})
                with self._case_lock:
                    self.case.address = name
                    self.case.address_reference = table_address
                self._reference_name = name
                self._set_address_validation("valid")
                return True, "", False

        # _probe_location_type 剛查過就沿用它的結果，別為了同一個地址
        # 再打一次 API——急案的每一次往返都是時間。
        probed = self._probed_result
        self._probed_result = None
        mrt_candidates = mrt_query_candidates(spoken) if location_type == "mrt" else None
        mrt_query = None
        if mrt_candidates:
            # 捷運站改成 addrCheck 認得的寫法再查，不沿用探測時用原話查的結果
            status, hint, mrt_query = self._query_mrt_candidates(mrt_candidates)
        elif probed is not None:
            status, hint, _api_reason = probed
        else:
            try:
                status, hint, _api_reason = verify_address_detail(
                    spoken, location_type, call_uuid=self._call_uuid
                )
            except Exception as exc:
                self._debug_print(f"{location_type}_validation_error", exc)
                status, hint = None, None

        if status is None:
            self._set_address_validation("error", reason=error_reason)
            # API 連不上（已隔 1 秒重查過）就算地址失敗，不請報案人重講，接著跑後面的流程
            return False, error_reason, False

        match = parse_landmark_hint(hint) if status is True else None
        if match and (
            match.matched in self._denied_landmarks
            or (match.resolved and match.resolved in self._denied_landmarks)
        ):
            # 這通已經被報案人否認過的地標不再提出來，跟查不到一樣處理
            self._debug_print("landmark_already_denied", match.matched)
            match = None
        if match is None:
            record_unresolved(
                spoken=spoken, reason=REASON_NOT_FOUND, location_type=location_type,
                api_hint=hint, call_uuid=self._call_uuid,
            )
            self._set_address_validation("invalid", reason=invalid_reason)
            self._retry_question = LANDMARK_NOT_FOUND_RETRY
            return False, invalid_reason, True

        with self._case_lock:
            if mrt_query:
                # 捷運的地址欄位放標準站名（實際查到的寫法），不放報案人的原話
                self.case.address = mrt_query
            self.case.address_reference = match.resolved or match.matched
        self._reference_name = match.matched
        if match.is_fuzzy:
            self._debug_print("landmark_fuzzy_match", {
                "spoken": spoken, "matched": match.matched, "resolved": match.resolved,
            })
            self._landmark_guess = (spoken, match, hint, location_type)
        self._record_address_candidate(
            spoken, source="api_suggested", api_status="valid", api_hint=hint,
        )
        self._set_address_validation("valid")
        return True, "", False

    def _query_mrt_candidates(
        self, candidates: tuple
    ) -> tuple[Optional[bool], Optional[str], Optional[str]]:
        """依序試捷運站的幾種寫法，第一個完全比對到的就採用；都沒有就用第一種寫法的結果。
        回 (status, hint, 採用的寫法)；連不上就直接停。"""
        first = None
        for query in candidates:
            status, hint, _reason = verify_address_detail(
                query, "mrt", call_uuid=self._call_uuid
            )
            if status is None:
                return None, hint, query
            if first is None:
                first = (status, hint, query)
            if status is True and not parse_landmark_hint(hint).is_fuzzy:
                return status, hint, query
        return first

    def _sample_landmark_guess(self, outcome: str) -> None:
        """把報案人對這個猜測的反應記進模糊比對紀錄（調門檻用）。"""
        spoken, match, hint, location_type = self._landmark_guess
        record_fuzzy_match(
            KIND_LANDMARK,
            spoken=spoken,
            matched=match.matched,
            resolved=match.resolved,
            outcome=outcome,
            alternatives=match.alternatives,
            api_hint=hint,
            location_type=location_type,
            session=getattr(self, "_session_tag", None),
        )

    def _deny_landmark_guess(self) -> None:
        """覆誦時報案人否認系統猜的地標：記下這個地標被否認過（這通不再提出來），
        記進模糊比對紀錄和無法判別表，清掉對照地址。"""
        spoken, match, hint, location_type = self._landmark_guess
        self._sample_landmark_guess(OUTCOME_DENIED)
        for v in (match.matched, match.resolved):
            if v:
                self._denied_landmarks.add(v)
        record_unresolved(
            spoken=spoken, reason=REASON_DENIED, location_type=location_type,
            matched=match.matched, resolved=match.resolved, api_hint=hint,
            call_uuid=self._call_uuid,
        )
        self._landmark_guess = None
        with self._case_lock:
            self.case.address_reference = None

    def _place_after_yes(self, answer: str, match: LandmarkMatch) -> Optional[str]:
        """回答開頭的「是／對」後面接了另一個地點，就回傳那個地點。

        以下情況都回傳 None，交給原本的是非判斷：
        - 只回「是」「是的」「不是」這類短答，後面沒有其他字。
        - 後面的地點完整包含在系統找到的地標名稱或地址裡（「是1號出口」），
          這時「是」就是肯定的意思。
        - 後面的字不像地點（「是啊沒錯」「對，就是那邊」）。
        - 開頭不是「是／對」（例如「不是，…」照原本的否認處理）。
        """
        text = re.sub(r"[，,。．.！!？?、\s]", "", answer or "")
        place = re.sub(r"^(?:就是|是的|對的|对的|是|對|对)+", "", text)
        if not place or place == text:
            return None
        if any(place in v for v in (match.matched, match.resolved) if v):
            return None
        try:
            names = {
                "mrt_names": list(load_mrt_location_names()),
                "landmark_names": list(load_landmark_names()),
            }
        except Exception as exc:
            self._debug_print("load_location_names_error", exc)
            names = {}
        if not classify_location_type(place, **names):
            return None
        return place

    def _clear_unconfirmed_landmark_components(self) -> None:
        """清掉未確認地標模糊比對誤帶進來的門牌元件。

        純地標查詢不會有報案人自己給的路名／門牌，road/number 只可能來自
        addrCheck 硬配的地標 resolved 地址（南機場夜市→中華路二段301巷）。
        未確認就不該留著污染派遣欄位；保留 district（報案人可能自己講過區）。
        """
        with self._case_lock:
            self.case.address_road = None
            self.case.address_number = None

    def _validate_location_once(
        self,
        *,
        allow_component_reasks: bool,
    ) -> tuple[bool, str, bool]:
        """
        完成並校驗當前地點。

        回傳 (成功, 原因, 是否允許完整重報一次)。元件補問本身最多兩次，
        用盡後不再額外重報；外部名單/API 校驗失敗可完整重報一次。
        """
        # 判型不受街路映射影響（看的是路/號/區的結構），所以先判型；
        # 門牌型態的街路映射延後到 addrCheck 查無才套用。
        self._normalize_location_fields()
        # 地標同音誤認（南亞夜市→南雅夜市）改由 _validate_landmark_like 先查地標表處理
        self._retry_question = None
        self._pole_address = None
        location_type = self._refresh_location_type()
        if not location_type:
            location_type = self._probe_location_type()
        if not location_type:
            return False, "無法判斷地址類別", False

        self._set_address_validation("pending")

        if location_type == "address":
            # 一般門牌地址走五步流程（補缺 → hint 導向 → 引導式），
            # 其餘型態維持原判斷邏輯。
            return self._resolve_street_address(
                allow_reasks=allow_component_reasks
            )

        if location_type == "intersection":
            self._apply_location_rules(self.case.address or "")
            if (
                not self.case.intersection_road2
                and allow_component_reasks
            ):
                for _ in range(2):
                    road1 = self.case.intersection_road1 or "這條路"
                    self._set_stage("location_intersection_reask")
                    self._ask_address_and_extract(
                        f"{road1}與哪條路或巷的路口？"
                    )
                    if self.case.intersection_road2:
                        break
            rebuilt = build_intersection_address(
                self.case.address_district,
                self.case.intersection_road1,
                self.case.intersection_road2,
            )
            if not rebuilt:
                return False, "交叉路口缺少第二條道路", False
            with self._case_lock:
                self.case.address = rebuilt
            self._normalize_location_fields()
            status, hint, api_reason = verify_address_detail(
                self.case.address or "", "intersection", call_uuid=self._call_uuid
            )
            if (
                status is False
                and api_reason == "ambiguous"
                and allow_component_reasks
                and self._ask_missing_component("district")
            ):
                # 沒講區、好幾區都有這個路口：只補問區，不用整個重講
                with self._case_lock:
                    self.case.address = build_intersection_address(
                        self.case.address_district,
                        self.case.intersection_road1,
                        self.case.intersection_road2,
                    )
                status, hint, api_reason = verify_address_detail(
                    self.case.address or "", "intersection", call_uuid=self._call_uuid
                )
            if status is True:
                self._set_address_validation("valid")
                return True, "", False
            if status is False:
                # 查不到：記進無法判別表，請報案人提供最近的門牌地址
                record_unresolved(
                    spoken=self.case.address, reason=REASON_NOT_FOUND,
                    location_type="intersection", api_hint=hint, call_uuid=self._call_uuid,
                )
                reason = addrcheck_failure_reason(api_reason)
                self._set_address_validation("invalid", reason=reason)
                self._retry_question = LANDMARK_NOT_FOUND_RETRY
                return False, reason, True
            self._set_address_validation("error", reason="地址驗測 API 無法使用")
            # API 連不上（已隔 1 秒重查過）就算地址失敗，不請報案人重講，接著跑後面的流程
            return False, "地址驗測 API 無法使用", False

        if location_type == "highway":
            return self._validate_highway(allow_component_reasks)

        if location_type == "streetlight":
            return self._validate_streetlight(allow_component_reasks)

        if location_type == "pole":
            return self._handle_pole(allow_component_reasks)

        if location_type in {"landmark", "mrt"}:
            return self._validate_landmark_like(location_type)

        return False, "不支援的地址類別", False

    def _validate_highway(self, allow_reasks: bool) -> tuple[bool, str, bool]:
        """高速公路、快速道路（11/19 改）。

        先看報案人有沒有講到三項：哪條路、方向、幾公里（看抽到的三個欄位，照報案人的說法存），
        缺哪一項就問哪一項，最多問 2 次；三項都有才送 addrCheck。
        送查時把三項轉成 addrCheck 認得的寫法（highway_addrcheck_query），只拿來查，不存。
        addrCheck 回有效就算地址成立（它會配到最近的里程點，公里數不一定跟報案人講的一樣），
        地址欄位放報案人講的三項組起來的字（「國一南下33K」），覆誦也念這串。
        問完還缺，或查不到，就記進無法判別表、算地址失敗（高速公路上沒有門牌可問）。
        """
        asks = 0
        question = self._highway_question()
        while question and allow_reasks and asks < 2:
            asks += 1
            self._set_stage("location_highway_reask")
            self._ask_address_and_extract(question)
            question = self._highway_question()
        if question:
            record_unresolved(
                spoken=self.case.address or "", reason=REASON_NOT_FOUND, location_type="highway",
                api_hint=None, call_uuid=self._call_uuid,
            )
            reason = "高速公路沒有講清楚路名、方向或公里數"
            self._set_address_validation("invalid", reason=reason)
            return False, reason, False

        name = self.case.highway_name
        direction = self.case.highway_direction
        km = self.case.highway_kilometer
        query = highway_addrcheck_query(name, direction, km)
        status, hint, api_reason = verify_address_detail(
            query, "highway", call_uuid=self._call_uuid
        )
        if status is None:
            self._set_address_validation("error", reason="地址驗測 API 無法使用")
            # API 連不上（已隔 1 秒重查過）就算地址失敗，不請報案人重講，接著跑後面的流程
            return False, "地址驗測 API 無法使用", False
        if status is True:
            with self._case_lock:
                self.case.address = build_highway_address(name, direction, km)
                self.case.address_reference = None
            self._set_address_validation("valid")
            return True, "", False

        record_unresolved(
            spoken=query, reason=REASON_NOT_FOUND, location_type="highway",
            api_hint=hint, call_uuid=self._call_uuid,
        )
        reason = addrcheck_failure_reason(api_reason)
        self._set_address_validation("invalid", reason=reason)
        return False, reason, False

    def _highway_question(self) -> Optional[str]:
        """高速公路三項（路名、方向、公里數）缺哪一項就問哪一項；三項都有回 None。"""
        has_name = bool(self.case.highway_name)
        has_km = bool(self.case.highway_kilometer)
        has_dir = bool(HIGHWAY_DIRECTION_RE.search(self.case.highway_direction or ""))
        if not has_name or (not has_km and not has_dir and not re.search(r"交流道|隧道", self.case.address or "")):
            return "請問在哪一條高速公路、南向或北向，以及幾公里處？"
        if not has_km and not has_dir:
            return "請問是南下北上幾公里處？"
        if not has_km:
            return "請問是幾公里處？"
        if not has_dir:
            # 台64（八里新店線）是東西向，只有向東、向西
            if re.search(r"64|六十四|八里新店", self.case.highway_name or ""):
                return "請問是往東還是往西？"
            return "請問是南下還是北上？"
        return None

    def _ask_streetlight_number(self) -> str:
        """報案人提到路燈但沒講編號（11/16）：問編號；回答有數字但不是 6 碼就再問一次；
        還是沒有編號也沒有地址，就問最近的門牌。回傳報案人最後一次的回答。"""
        self._set_stage("location_streetlight_ask")
        answer = self._ask_address_and_extract(STREETLIGHT_ASK_NUMBER)
        self._clear_unusable_address()
        if not is_usable_address(self.case.address) and re.search(r"[\d零〇一二兩三四五六七八九]", answer):
            self._awaiting_streetlight_number = True
            answer = self._ask_address_and_extract(STREETLIGHT_ASK_NUMBER)
        self._awaiting_streetlight_number = False
        self._clear_unusable_address()
        if not is_usable_address(self.case.address):
            answer = self._ask_address_and_extract(POLE_ASK_DOOR)
            # 回答門牌時又講到路燈（「路燈旁邊那間」）也不再回頭問編號
            self._awaiting_streetlight_number = False
        return answer

    def _validate_streetlight(self, allow_reasks: bool) -> tuple[bool, str, bool]:
        """路燈（11/06 地址規則）：送「路燈＋編號」、不指定型態；回傳開頭是「路燈定位成功」才算查到，
        其他（例如編號不存在時配到「公園路燈管理處」）一律當查不到。
        地址欄位放「路燈390001」，對照地址放查到的地址，覆誦兩個一起念。

        查不到時（11/16）：請報案人重念一次編號再查；還是查不到就改問最近的門牌；
        門牌也給不出來，由 _mark_pole_address 保留「路燈＋編號」標記給受理員，流程繼續。"""
        spoken = self.case.address or ""
        query = extract_streetlight_or_pole(spoken) or spoken
        for attempt in range(2):
            status, hint, _api_reason = verify_address_detail(query, None, call_uuid=self._call_uuid)
            if status is None:
                self._set_address_validation("error", reason="地址驗測 API 無法使用")
                # API 連不上（已隔 1 秒重查過）就算地址失敗，不請報案人重講，接著跑後面的流程
                return False, "地址驗測 API 無法使用", False
            if status is True and (hint or "").startswith("路燈定位成功"):
                # 「路燈定位成功：新北市八里區龍源里龍米路一段*號（燈桿 390001）」取中間的地址
                found = re.search(r"[：:]\s*(.+?)\s*(?:（燈桿.*）)?$", hint)
                with self._case_lock:
                    self.case.address = query
                    self.case.address_reference = found.group(1) if found else None
                self._reference_name = None
                self._set_address_validation("valid")
                return True, "", False
            record_unresolved(
                spoken=query, reason=REASON_NOT_FOUND, location_type="streetlight",
                api_hint=hint, call_uuid=self._call_uuid,
            )
            if attempt or not allow_reasks:
                break
            # 第一次查不到：請報案人重念一次編號
            self._set_stage("location_streetlight_reask")
            # 重念時通常只講數字，先標成在等路燈編號，才不會被當成別的地址去抽
            self._awaiting_streetlight_number = True
            answer = self._ask_address_and_extract(STREETLIGHT_RECHECK)
            self._awaiting_streetlight_number = False
            again = extract_streetlight_or_pole(answer) or ""
            if not again.startswith("路燈"):
                number = extract_streetlight_number_only(answer)
                again = "路燈" + number if number else ""
            if not again:
                # 沒有重念編號，改講了別的地址（例如門牌）就照那個地址走
                answer_addr = self.case.address
                if (
                    is_usable_address(answer_addr)
                    and answer_addr != spoken
                    and classify_location_type(answer_addr) != "streetlight"
                ):
                    return self._validate_location_once(allow_component_reasks=True)
                break
            query = again
        with self._case_lock:
            self.case.address = query
        self._set_address_validation("invalid", reason="查無此路燈編號")
        self._retry_question = LANDMARK_NOT_FOUND_RETRY
        # 接著會問門牌；門牌也給不出來時，用這個保留「路燈＋編號」給受理員
        self._pole_address = query
        return False, "查無此路燈編號", True

    def _handle_pole(self, allow_reasks: bool) -> tuple[bool, str, bool]:
        """電線桿（11/06 地址規則）：先問最近的門牌，有門牌就改走門牌流程；
        沒有才把電線桿當地址，不覆誦、不算已確認，由 _mark_pole_address 標記給受理員。"""
        pole_text = self.case.address or ""
        if allow_reasks:
            self._set_stage("location_pole_reask")
            self._ask_address_and_extract(POLE_ASK_DOOR)
            answer_addr = self.case.address
            if (
                is_usable_address(answer_addr)
                and answer_addr != pole_text
                and classify_location_type(answer_addr) != "pole"
            ):
                return self._validate_location_once(allow_component_reasks=True)
        with self._case_lock:
            self.case.address = pole_text
        self._pole_address = pole_text
        return False, "地址為電線桿編號，報案人無法提供門牌，未驗證", False

    def _mark_pole_address(self) -> None:
        """電線桿（或查不到的路燈編號）當地址：保留報案人講的電線桿、路燈編號（不換成其他候選），
        列重要案件、加「地址未確認」，錯誤原因寫明沒有驗證，流程繼續。"""
        if self._pole_address.startswith("路燈"):
            reason = "查無此路燈編號，報案人無法提供門牌，未驗證"
        else:
            reason = "地址為電線桿編號，報案人無法提供門牌，未驗證"
        with self._case_lock:
            self.case.address = self._pole_address
            self.case.address_confirmed = False
            self.case.address_suspect_error = True
            self.case.address_error_reason = reason
            self.case.address_validation_status = None
            self.case.ImportantCase = important_case_level(self.case.ImportantTag, 1)
            self.case.ImportantTag = merge_important_tags(self.case.ImportantTag, ["地址未確認"])
        self._notify_case_update()

    def _complete_and_validate_location(self) -> tuple[bool, str]:
        ok, reason, retryable = self._validate_location_once(
            allow_component_reasks=True
        )
        if ok or not retryable:
            return ok, reason

        # 一般門牌地址的重試（hint 導向補問 + 引導式）已在
        # _resolve_street_address 內完成，不再整段清空重報——那正是
        # 09-04「只有門牌號錯卻要報案人重講整個地址」的原因。
        if self.case.location_type == "address" and not retryable:
            return ok, reason

        self._set_stage("location_validation_reask")
        self._reset_location_for_correction()
        self._notify_case_update()
        self._ask_address_and_extract(self._retry_question or GENERIC_ADDRESS_RETRY)
        if not is_usable_address(self.case.address):
            return False, "重新提供的地址仍無法抽取"
        ok, reason, _ = self._validate_location_once(
            allow_component_reasks=False
        )
        return ok, reason

    def _run_address_flow(
        self,
        *,
        stage_ask: str,
        stage_confirm: str,
        dispatch_line: str,
        ask_questions: tuple[str, ...],
    ) -> None:
        """地址流程外層：不論由哪個分支離開，結束後都把地點上鎖。

        內層有多個提前 return（抽取失敗／校驗失敗／確認成功…），統一在
        finally 上鎖，之後 _apply_location_rules 不再覆寫已成立的地點。
        """
        switched = False
        try:
            self._run_address_flow_inner(
                stage_ask=stage_ask,
                stage_confirm=stage_confirm,
                dispatch_line=dispatch_line,
                ask_questions=ask_questions,
            )
        except MainCategorySwitched:
            switched = True
            raise
        finally:
            if not switched:
                self._address_locked = True
                self._note_address_questions_finished()

    def _run_address_flow_inner(
        self,
        *,
        stage_ask: str,
        stage_confirm: str,
        dispatch_line: str,
        ask_questions: tuple[str, ...],
    ) -> None:
        """五步地址流程。

        1. 先從歷史對話補抽地址（每次進流程走一次，不是每輪）
        2. 仍無地址才開口問；模糊比對 → 判型 → 分型處理
        3. addrCheck 驗證，用 hint 決定下一句問話
        4. 仍不成立走引導式逐級詢問
        5. 還是不行就把候選與提示回報給受理員，流程繼續往下走
        """
        self._set_stage(stage_ask)

        # ── 第一步：歷史對話已講過的地址 ────────────────────────────────
        self._ensure_address_from_caller_history()
        self._record_address_candidate(self.case.address, source="history")
        self._notify_case_update()

        # 市話已寫入完整地址：先核對，不再問「請問事發地址」。
        if self._incoming_address_pending and is_usable_address(self.case.address):
            if self._confirm_incoming_landline_address():
                self._incoming_address_pending = False
                self._incoming_address_accepted = True

        # ── 第二步：沒有地址才問。問句依樓層規則表決定要不要帶「幾樓」 ──
        # 行動預填只到區名時，usable 也要問原本的地址問句。
        addr_asks = 0
        ask_max = min(2, len(ask_questions))
        while (addr_asks < ask_max or self._awaiting_streetlight_number) and (
            not is_usable_address(self.case.address)
            or (addr_asks == 0 and self._address_is_mobile_district_only())
        ):
            if self._awaiting_streetlight_number:
                # 報案人提到路燈但沒講編號：改問編號、再不行問門牌，問完就不再問一般的地址問句
                answer = self._ask_streetlight_number()
                addr_asks = ask_max
            else:
                addr_q = ask_questions[addr_asks]
                if addr_asks:
                    addr_q = self._narrowed_reask(addr_q)
                if not self._should_ask_floor():
                    addr_q = addr_q.replace("？幾樓？", "？").replace("幾樓？", "")
                addr_asks += 1
                self._debug_print("address_ask", {"n": addr_asks, "q": addr_q})
                answer = self._ask_address_and_extract(addr_q)
            self._clear_unusable_address()
            if not is_usable_address(self.case.address):
                self._try_extract_address(answer)
                self._clear_unusable_address()
            # 模糊比對在 _normalize_location_fields 內，會記下音近猜測供核對。
            self._normalize_location_fields()
            # 第一輪就要接住段/巷弄。報案人常講「新豐街。那個20巷6號1樓」，
            # 標點與贅詞把巷弄和路名隔開，路名 regex 抽不到，覆誦時就漏了
            #（實測 03:20 新豐街20巷、03:12 大觀路28巷 都中招）。
            if self._merge_lane_into_road(answer):
                self._rebuild_street_address()
            self._record_address_candidate(
                self.case.address, source="caller_stated"
            )
            self._notify_case_update()

        if not is_usable_address(self.case.address):
            self._debug_print("address_ask_exhausted", {"asks": addr_asks})
            self._mark_address_failure("地址抽取失敗")
            return

        self._ask_dropped_address_details()

        if addr_asks == 0:
            self._debug_print("skip_address_ask", self.case.address)

        valid, reason = self._complete_and_validate_location()
        if not valid:
            self._mark_address_failure(reason or "地址校驗失敗")
            return

        # 市話剛剛已核對過，驗證通過就不再問第二次「確定是這個地址嗎？」。
        if self._incoming_address_accepted:
            with self._case_lock:
                self.case.address_confirmed = True
                self.case.address_suspect_error = False
                self.case.address_error_reason = None
            self._notify_case_update()
            self._say(dispatch_line)
            return

        self._set_stage(stage_confirm)
        for _confirm_attempt in range(2):
            current_addr_display = self.case.display_address()
            if self._district_guess:
                # 行政區是音近猜的，覆誦時必須把區單獨點出來讓報案人否認。
                confirm_q = (
                    f"我聽到的地址是{current_addr_display}，"
                    f"請確認行政區是「{self._district_guess[1]}」對嗎？"
                )
            else:
                confirm_q = f"確定是{self._confirm_address_text()}這個地址嗎？"
            addr_before_confirm = self.case.address
            self._arm_confirm_llm(
                confirm_q, current_addr_display, with_address_true=True,
            )
            try:
                confirm_text = self._ask_and_extract(confirm_q)
                # 報案人常在覆誦時才補上巷弄（「還有31巷」）；先併進路名再判斷，
                # 地址因此變動時下面會走更正重驗。
                if self._merge_lane_into_road(confirm_text):
                    self._rebuild_street_address()

                confirmed = parse_yes_no_for_question(confirm_q, confirm_text)
                # 覆誦當下報案人常一邊說「對」一邊補上新地址，那輪的抽取會把
                # case.address 就地改掉。若只看「對」就標成已確認，case 會顯示
                # 「已確認、有效」但存的其實是沒驗證過的地址（2026-09-02 那通
                # 驗的是 61巷、存的是二十六11巷）。地址變了就一律當更正重驗。
                if (
                    is_usable_address(self.case.address)
                    and self.case.address != addr_before_confirm
                ):
                    self._debug_print("address_changed_during_confirm", {
                        "before": addr_before_confirm, "after": self.case.address,
                    })
                    confirmed = None
                new_address = None
                addr_update = self._resolve_address_correction(
                    confirm_text, confirm_q, current_addr_display,
                )
                if self._llm:
                    try:
                        confirm_result = self._prefetched_confirmation(
                            question=confirm_q,
                            caller_text=confirm_text,
                            current_address=current_addr_display,
                        )
                        self._debug_print("extract_confirmation", confirm_result)
                        if confirm_result.get("confirmed") is not None:
                            confirmed = confirm_result.get("confirmed")
                        new_address = confirm_result.get("new_address")
                    except Exception as exc:
                        self._debug_print("extract_confirmation_error", exc)
                # 確認結果已經讀完。後面若要補問地址，不能再帶這輪的確認預取。
                self._clear_turn_llm_prefetch()

                # addrCheck 用猜的地標：報案人回「是＋另一個地點」（例如「是板橋火車站」）時，
                # 「是」只是連接詞，改用後面那個地點重新查
                guess = self._landmark_guess
                place = self._place_after_yes(confirm_text, guess[1]) if guess else None
                corrected = place or addr_update or new_address
                if (
                    not is_usable_address(corrected)
                    and confirmed is None
                    and self.case.address != addr_before_confirm
                ):
                    # 本輪抽取已經把地址換掉，但 correction 沒抽出東西——
                    # 直接拿改後的地址走重驗，別讓它未經驗證就留下。
                    corrected = self.case.address
                if is_usable_address(corrected):
                    if guess:
                        self._deny_landmark_guess()
                    with self._case_lock:
                        self.case.address = corrected
                        self.case.address_confirmed = None
                        self.case.location_type = None
                        self.case.address_district = None
                        self.case.address_road = None
                        self.case.address_number = None
                        self.case.intersection_road1 = None
                        self.case.intersection_road2 = None
                        self.case.highway_name = None
                        self.case.highway_direction = None
                        self.case.highway_kilometer = None
                        self.case.address_validation_status = "pending"
                        self.case.jurisdiction_office = None
                        self.case.address_reference = None
                    self._apply_location_rules(corrected or "")
                    valid, reason = self._complete_and_validate_location()
                    if not valid:
                        self._mark_address_failure(reason or "更正地址校驗失敗")
                        return
                    continue

                if guess and (confirmed is False or is_uncertain_answer(confirm_text)):
                    # 報案人否認、或說不知道系統猜的地標：丟掉猜測，請報案人重講地點再查一次
                    self._deny_landmark_guess()
                    self._set_stage("location_validation_reask")
                    self._reset_location_for_correction()
                    self._notify_case_update()
                    self._clear_turn_llm_prefetch()
                    self._ask_address_and_extract(GENERIC_ADDRESS_RETRY)
                    if not is_usable_address(self.case.address):
                        self._mark_address_failure("重新提供的地址仍無法抽取")
                        return
                    valid, reason = self._complete_and_validate_location()
                    if not valid:
                        self._mark_address_failure(reason or "更正地址校驗失敗")
                        return
                    continue

                if confirmed is True:
                    if guess:
                        self._sample_landmark_guess(OUTCOME_CONFIRMED)
                        self._landmark_guess = None
                    # 報案人確認過，音近猜測不再是未驗證資訊。
                    self._district_guess = None
                    with self._case_lock:
                        if self.case.location_type in ("landmark", "streetlight"):
                            # 地標、路燈送出去的地址跟覆誦念的一樣：「板橋區圖書館（新北市板橋區篤行路二段133號）」
                            # 「路燈390001（新北市八里區龍源里龍米路一段）」（11/19 使用者決定）
                            self.case.address = self._confirm_address_text()
                        self.case.address_confirmed = True
                        self.case.address_suspect_error = False
                        self.case.address_error_reason = None
                    self._notify_case_update()
                    # 只講地址確認；派車改在次案類確定後講（_announce_dispatch）。
                    # 參數名稱沿用 dispatch_line，因為廠商的地址測試用這個名稱呼叫。
                    self._say(dispatch_line)
                    return
            finally:
                self._clear_turn_llm_prefetch()

        self._mark_address_failure("報案人未能明確確認地址")
        return

    # ── 救護 handler ──────────────────────────────────────────────────────────

    def _run_救護(self) -> None:
        """救護類別完整對話 SOP。"""

        # ════════════════════════════════════════════════════════
        # 階段 1：詢問地址 → 複讀確認（救護車已派出要等次案類確定後才講）
        # ════════════════════════════════════════════════════════
        self._main_reclassify_enabled = True
        try:
            if not self._should_skip_address_flow():
                self._run_address_flow(
                    stage_ask="救護_location",
                    stage_confirm="救護_location_confirm",
                    dispatch_line="已確認地址。",
                    ask_questions=build_address_ask_questions(
                        include_floor=address_ask_should_include_floor(
                            self.case.full_caller_text()
                        ),
                        flow="救護",
                    ),
                )
            if self.case.main_category in _SWITCHABLE_MAIN_CATS - {"救護"}:
                return

            # ════════════════════════════════════════════════════════
            # 此時：收集所有輪報案人文字 → 關鍵詞直判 / 次分類器
            # ════════════════════════════════════════════════════════
            # 判得出次案類就不追問（承辦問卷反映已經講過症狀還被重複問）；
            # 判不出來才依序問 EMS_SUB_REASK_QUESTIONS 兩句，每問一句重判一次，
            # 兩句問完還判不出來就轉真人（承辦 11/06 反映不該一判不出就走救護-其它）。
            sub_cat, sub_conf, sub_source, margin = self._do_sub_classify(
                self.case.full_caller_text(), "救護")
            for question in EMS_SUB_REASK_QUESTIONS:
                if _ems_sub_settled(sub_cat, sub_conf, sub_source, margin):
                    break
                self._ask_and_extract(question)
                sub_cat, sub_conf, sub_source, margin = self._do_sub_classify(
                    self.case.full_caller_text(), "救護")
            if not _ems_sub_settled(sub_cat, sub_conf, sub_source, margin):
                self._transfer_to_human(f"救護次案類判不出來：{sub_cat} {sub_conf}")

            with self._case_lock:
                self.case.sub_category = sub_cat
                self.case.sub_conf     = sub_conf
                self.case.suspected_sub_category = (
                    sub_cat if sub_source == "hard_rule" else None
                )
            # 定次案類之前講的話是在還沒有次案類時抽的，次案類的欄位沒抽到
            self._reextract_for_new_sub()
            self._emit_classification(
                main=self.case.main_category,
                main_conf=self.case.main_conf,
                sub=sub_cat,
                sub_conf=sub_conf,
                sub_source=sub_source,
            )
            self._notify_case_update()
            self._set_stage("救護_sub_classified")
            self._announce_dispatch("救護車已派出了歐。")
        except MainCategorySwitched:
            raise
        finally:
            self._main_reclassify_enabled = False

        # ── 進入子類前：關鍵欄位若仍空，對最近一則回答再跑一次 LLM 全欄位抽取 ─
        if not self._is_field_filled("symptoms"):
            pairs = self._iter_caller_qa_pairs()
            if pairs:
                last_q, last_a = pairs[-1]
                self._extract_all_fields_from_reply(last_a, question=last_q)
                self._notify_case_update()

        # ── 取得次類別 handler（可在對話中途因重分類切換並重入）──────────────
        self._sub_reclassify_enabled = True
        try:
            while True:
                try:
                    handler = get_handler(self.case.sub_category)
                    # 救護的次案類都有照題目表問的流程；萬一登記表漏了某個次案類，轉真人，不讓程式出錯中斷
                    if hasattr(handler, "run_subtype_flow"):
                        handler.run_subtype_flow(self)
                    else:
                        self._transfer_to_human(f"救護次案類沒有對應的流程：{self.case.sub_category}")
                    break
                except SubCategorySwitched as sw:
                    self._debug_print(
                        "sub_switched_restart",
                        {"old": sw.old, "new": sw.new},
                    )
                    continue
        finally:
            self._sub_reclassify_enabled = False

        # ════════════════════════════════════════════════════════
        # 階段 4：案情摘要回填（不對報案人複誦，僅更新欄位供 UI 顯示）
        # ════════════════════════════════════════════════════════
        self._set_stage("救護_summary_confirm")
        self._update_case_summary()
        self._notify_case_update()

        # ════════════════════════════════════════════════════════
        # 階段 5：報案人訊息 + 流程結束（委派給次類別 handler）
        # ════════════════════════════════════════════════════════
        handler = get_handler(self.case.sub_category)
        handler.collect_caller_info(self)

    # ── 火警 handler ──────────────────────────────────────────────────────────

    def _run_火警(self) -> None:
        """火警地址確認後：Q1/Q2 分流 → 垂片 A/B1/B2/C → 安全提示 → 回撥確認。"""
        from handlers.火警通用 import HuoJingGenericHandler

        # ════════════════════════════════════════════════════════
        # 階段 1：詢問地址（首問同救護；不可用再追問建物/路燈）→ 覆頌
        #（消防車已派出要等案類分析完才講，見火警通用 run_generic_flow）
        # ════════════════════════════════════════════════════════
        self._main_reclassify_enabled = True
        try:
            if not self._should_skip_address_flow():
                self._run_address_flow(
                    stage_ask="火警_location",
                    stage_confirm="火警_location_confirm",
                    dispatch_line="已確認地址。",
                    ask_questions=build_address_ask_questions(
                        include_floor=address_ask_should_include_floor(
                            self.case.full_caller_text()
                        ),
                        flow="火警",
                    ),
                )
        finally:
            self._main_reclassify_enabled = False
        if self.case.main_category in _SWITCHABLE_MAIN_CATS - {"火警"}:
            return

        # ════════════════════════════════════════════════════════
        # 階段 2：建物 / 非建物分流 + 對應垂片細節
        # ════════════════════════════════════════════════════════
        handler = HuoJingGenericHandler()
        handler.run_generic_flow(self)

        # ════════════════════════════════════════════════════════
        # 階段 3：案情摘要回填
        # ════════════════════════════════════════════════════════
        self._set_stage("火警_summary_confirm")
        self._update_case_summary()
        self._notify_case_update()

        # ════════════════════════════════════════════════════════
        # 階段 4：回撥電話、稱呼確認 + 流程結束
        # ════════════════════════════════════════════════════════
        handler.collect_caller_info(self)

    # ── 緊急救援 handler ──────────────────────────────────────────────────────

    def _accepted_emergency_sub(self) -> tuple:
        """硬規則或夠有把握的分類器才算次案類定了。回傳 (sub, conf, source)，否則空。"""
        text = (self.case.full_caller_text() or "").strip()
        sub, conf, source, margin = self._do_sub_classify(text, "緊急救援")
        if source == "hard_rule" and sub:
            return sub, conf, source
        if (
            source == "classifier"
            and sub
            and conf is not None
            and conf >= EMERGENCY_BERT_CONF_THRESHOLD
            and (margin is None or margin >= SUB_MARGIN_THRESHOLD)
        ):
            return sub, conf, source
        return None, None, None

    def _settle_emergency_subcategory(self) -> None:
        """
        判次案類（使用者 11/05 決定的問法），次案類還判不出來才問：
        - 報案人還沒講發生什麼事 → 問「請描述發生什麼事需要救援？」
        - 還是判不出來 → 再問「是有人受傷，還是有人困住出不來嗎？」
        - 兩句都問完還是判不出來就不再問。已有次案類（例如從火警轉過來的車禍救助）兩句都不問。
        """
        from emergency_tab_map_119 import INCIDENT_QUESTION, INCIDENT_REASK_QUESTION

        self._set_stage("緊急救援_incident")
        sub, conf, source = self._accepted_emergency_sub()
        if not sub and not self.case.sub_category and not self._is_field_filled("incident_description"):
            self._ask_and_extract(INCIDENT_QUESTION)
            sub, conf, source = self._accepted_emergency_sub()
        if not sub and not self.case.sub_category:
            self._ask_and_extract(INCIDENT_REASK_QUESTION)
            sub, conf, source = self._accepted_emergency_sub()
        if sub:
            with self._case_lock:
                self.case.sub_category = sub
                self.case.sub_conf = conf
                if source == "hard_rule":
                    self.case.suspected_sub_category = sub
                elif self.case.suspected_sub_category not in (None, sub):
                    self.case.suspected_sub_category = None
            self._emit_classification(
                main=self.case.main_category,
                main_conf=self.case.main_conf,
                sub=sub,
                sub_conf=conf,
                sub_source=source,
            )
        # 次案類定了（這裡定的、前面硬規則先定的都算），
        # 用這個次案類的欄位把整通報案人講過的話重抽一次：之前每輪抽取時還沒有這個次案類，它的欄位沒抽到
        if self.case.sub_category:
            self._reextract_for_new_sub()
        self._notify_case_update()

    def _run_緊急救援(self) -> None:
        """緊急救援：地址之後定次案類，有次案類就照 1106 xlsx 題目表問，最後收報案人資訊。"""
        from handlers.緊急救援通用 import JinJiJiuYuanGenericHandler

        # ════════════════════════════════════════════════════════
        # 階段 1：詢問地址（首問同救護；不可用再追問建物/路燈）→ 覆頌
        #（救護人員已經派出要等問完發生什麼事才講，見緊急救援通用 run_generic_flow）
        # ════════════════════════════════════════════════════════
        self._main_reclassify_enabled = True
        try:
            if not self._should_skip_address_flow():
                self._run_address_flow(
                    stage_ask="緊急救援_location",
                    stage_confirm="緊急救援_location_confirm",
                    dispatch_line="已確認地址。",
                    ask_questions=build_address_ask_questions(
                        include_floor=address_ask_should_include_floor(
                            self.case.full_caller_text()
                        ),
                        flow="緊急救援",
                    ),
                )
        finally:
            self._main_reclassify_enabled = False
        if self.case.main_category in _SWITCHABLE_MAIN_CATS - {"緊急救援"}:
            return

        # 地址確認後先用硬規則記次案類；每一輪回答也會再跑。題目仍走通用流程。
        self._refresh_hard_subcategory_only()

        # ════════════════════════════════════════════════════════
        # 階段 2：詢問發生什麼事情
        # ════════════════════════════════════════════════════════
        handler = JinJiJiuYuanGenericHandler()
        handler.run_generic_flow(self)

        # ════════════════════════════════════════════════════════
        # 階段 3：案情摘要回填
        # ════════════════════════════════════════════════════════
        self._set_stage("緊急救援_summary_confirm")
        self._update_case_summary()
        self._notify_case_update()

        # ════════════════════════════════════════════════════════
        # 階段 4：報案人訊息 + 流程結束
        # ════════════════════════════════════════════════════════
        handler.collect_caller_info(self)

    # ── 災害 handler ──────────────────────────────────────────────────────────

    def _run_災害(self) -> None:
        """災害地址確認後：子類只記錄，所有子類走同一套通用題。"""
        from handlers.災害通用 import ZaiHaiGenericHandler

        # 地址階段仍可改判主類；進通用題後關閉，跟救護、火警、緊急救援一樣。
        self._main_reclassify_enabled = True
        try:
            if not self._should_skip_address_flow():
                self._run_address_flow(
                    stage_ask="災害_location",
                    stage_confirm="災害_location_confirm",
                    dispatch_line="已確認地址。",
                    ask_questions=build_address_ask_questions(
                        include_floor=address_ask_should_include_floor(
                            self.case.full_caller_text()
                        ),
                        flow="災害",
                    ),
                )
        finally:
            self._main_reclassify_enabled = False
        if self.case.main_category in _SWITCHABLE_MAIN_CATS - {"災害"}:
            return

        # 地址確認後、通用題開始前再辨一次。地址過程中每一輪也會辨。
        # 判不出來的追問、派車句寫在 handlers/災害通用.py
        self._refresh_disaster_subtype_from_bert()

        handler = ZaiHaiGenericHandler()
        handler.run_generic_flow(self)

        self._set_stage("災害_summary_confirm")
        self._update_case_summary()
        self._notify_case_update()

        handler.collect_caller_info(self)

    # ── 檢舉投訴 handler ──────────────────────────────────────────────────────

    def _run_檢舉投訴(self) -> None:
        """檢舉投訴：投訴項目 → 次案類 → 投訴內容 → 地址 → 報案人資訊、回覆、補充（題目見 complaint_flow_119）。"""
        from handlers.檢舉投訴通用 import JianJuTouSuGenericHandler

        JianJuTouSuGenericHandler().run(self)

    def _append_complaint_content(self, text: str) -> None:
        piece = (text or "").strip()
        if not piece:
            return
        with self._case_lock:
            current = (self.case.complaint_content or "").strip()
            self.case.complaint_content = f"{current}\n{piece}" if current else piece
        self._notify_case_update()

    def _fields_category(self) -> Optional[str]:
        """
        抽取、寫入欄位時用哪個大類的欄位，就是目前的主案類。
        回報在對上案類之前不套任何父類；對上已登記的救護子類後改用救護欄位。
        """
        if self.case.main_category == "回報":
            return self._report_parent_category
        return self.case.main_category

    def _switch_fire_to_vehicle_rescue(self) -> None:
        """
        火警 1104 xlsx 交通工具備註：沒有火、車上有人出不來 → 改判緊急救援-車禍救助（使用者 11/04 決定），
        並轉真人（見 _switch_to_emergency_and_transfer）。
        """
        from emergency_tab_map_119 import CRASH

        self._debug_print("fire_to_vehicle_rescue", {
            "火煙狀況": self.case.fire_or_smoke, "人員受困": self.case.trapped_status,
        })
        self._switch_to_emergency_and_transfer("火警", CRASH, "火警沒有火、車上有人出不來，改判緊急救援-車禍救助")

    def _switch_to_emergency_and_transfer(self, old_cat: str, sub: str, reason: str) -> None:
        """
        照 xlsx 規則改判緊急救援（救護改判、火警轉車禍救助）時，案件太複雜，轉真人交給受理員（使用者 11/06 決定）：
        - 原案類已經問到的關鍵要素全部留在案件裡，受理員才看得到已經問到的重點
        - 次案類換成指定的緊急救援次案類，用緊急救援的欄位把整通報案人講過的話重抽一次，只補空的
        - 火警垂片、火警派遣等級不是關鍵要素，換成緊急救援後清掉
        已經轉接過（真人接手、系統只在旁聽）時只改案類、重抽，不再講話。
        """
        with self._case_lock:
            self.case.main_category = "緊急救援"
            self.case.main_conf = 1.0
            self.case.sub_category = sub
            self.case.sub_conf = 1.0
            self.case.suspected_sub_category = None
            self.case.fire_tab = None
            if old_cat == "火警":
                self.case.level = 0
        self._reextract_for_new_sub(sub_fields_only=False)
        self._emit_classification(
            main="緊急救援", main_conf=1.0, sub=sub, sub_conf=1.0, sub_source="hard_rule",
        )
        self._notify_case_update()
        self._transfer_to_human(reason)

    def _switch_disaster_to_fire(self) -> None:
        """
        災害 1106 xlsx 火煙狀況備註：有火有煙、有火無煙、無火有煙 → 改判火警（使用者 11/06 決定）。
        中斷災害，改走火警的題目，跟一般換主案類一樣（清掉災害欄位、用新大類重抽報案人講過的話）。
        地址已確認過不重問；派車整通只講一次，災害講過就不再講；改判時不對報案人講話。
        """
        self._debug_print("disaster_to_fire", {
            "火煙狀況": self.case.fire_or_smoke, "次案類": self.case.sub_category,
        })
        self._apply_main_switch("災害", "火警", 1.0)
        raise MainCategorySwitched("災害", "火警")

    def _switch_emergency_to_fire(self, tab: str) -> None:
        """
        緊急救援 1106 xlsx 火煙狀況備註：車禍救助、瓦斯漏氣看得到火或煙（有火有煙、有火無煙、無火有煙）
        → 改判火警，直接走指定的垂片（車禍救助 B1、瓦斯漏氣 A），不再問「什麼東西在燒」（使用者 11/05 決定）。
        中斷緊急救援，改走火警的題目，跟一般換主案類一樣（清掉緊急救援欄位、用新大類重抽報案人講過的話）；
        火煙狀況、人員受困、場所用途跟火警共用欄位，帶過去不重問。
        地址已確認過不重問；派車整通只講一次，緊急救援講過就不再講；改判時不對報案人講話。
        """
        self._debug_print("emergency_to_fire", {
            "火煙狀況": self.case.fire_or_smoke, "次案類": self.case.sub_category, "垂片": tab,
        })
        # 垂片先設好：換大類時會用火警的欄位重抽報案人講過的話，抽哪些欄位要看垂片
        with self._case_lock:
            self.case.fire_tab = tab
        self._apply_main_switch("緊急救援", "火警", 1.0)
        raise MainCategorySwitched("緊急救援", "火警")

    def _escalate_main_to_emergency(
        self,
        sub: str,
        reason: str,
        line: Optional[str] = "這需要破門，我已為您加派消防車前往。",
        *,
        transfer: bool = False,
    ) -> bool:
        """
        救護 xlsx 備註要改判緊急救援時（車禍有人受困、墜落還沒跳下或卡住、上吊、溺水、需破門），
        改判成緊急救援的 sub 次案類（各救護次案類對到哪一個，使用者 11/06 決定）。
        - 預設不轉真人，改問緊急救援 sub 的題目表（使用者 11/24 決定）：跟其他換主案類一樣，
          救護才有的欄位清掉、用緊急救援的欄位把整通對話重抽，再從緊急救援的流程重新開始；
          地址不重問，派車句講過不重講。sub 是「其他」時，緊急救援流程本身會轉真人。
        - transfer=True 維持轉真人（燒炭講到要破門）：救護問到的關鍵要素留著給受理員看，
          見 _switch_to_emergency_and_transfer。
        - 已經轉給真人（系統只在旁邊聽）時，不能再重新開始問題目，也走轉真人那段：只改案類、重抽，不講話。
        line 只有破門講（廠商原句）；其他改判傳 None：
        轉緊急救援的銜接語還沒設計，使用者 10/28 決定先不講，待跟承辦討論。
        已經是緊急救援就不改判，回傳 False。
        """
        if self.case.main_category == "緊急救援":
            return False
        self._debug_print("escalate_to_emergency", {
            "reason": reason, "救護次案類": self.case.sub_category, "緊急救援次案類": sub,
            "轉真人": transfer,
        })
        if line and not self._bridged:
            self._say(line)
        if transfer or self._bridged:
            self._switch_to_emergency_and_transfer("救護", sub, f"救護改判緊急救援-{sub}：{reason}")
            return True
        self._migrate_case_for_main_switch("救護", "緊急救援")
        with self._case_lock:
            self.case.main_category = "緊急救援"
            self.case.main_conf = 1.0
            self.case.sub_category = sub
            self.case.sub_conf = 1.0
        # 次案類先設好再重抽：緊急救援抽哪些欄位要看次案類
        self._reextract_for_new_sub(sub_fields_only=False)
        self._emit_classification(
            main="緊急救援", main_conf=1.0, sub=sub, sub_conf=1.0, sub_source="hard_rule",
        )
        self._notify_case_update()
        raise MainCategorySwitched("救護", "緊急救援")


# ─── CLI 快速測試入口 ─────────────────────────────────────────────────────────

def _cli_main():
    """CLI 快速測試（不載入 GPU 模型，僅測試對話流程）。"""
    import argparse, json as _json

    parser = argparse.ArgumentParser(description="119 SOP 引擎 CLI 測試")
    parser.add_argument("--no-main-clf", action="store_true", help="不載入主分類器")
    parser.add_argument("--no-sub-clf",  action="store_true", help="不載入子分類器")
    parser.add_argument("--no-llm",      action="store_true", help="不載入 LLM")
    parser.add_argument("--debug",       action="store_true", help="印出 LLM 輸入輸出")
    args = parser.parse_args()

    main_clf = None
    sub_clf  = None
    llm      = None

    if not args.no_main_clf:
        try:
            import sys, os
            sys.path.insert(0, os.path.dirname(__file__))
            from inference_pipeline import HierarchicalClassifier
            main_clf = HierarchicalClassifier()
            print("[INFO] 主分類器已載入")
        except Exception as e:
            print(f"[WARN] 主分類器載入失敗（跳過）: {e}")

    if not args.no_sub_clf:
        try:
            from classifier_with_llm import build_classifiers
            sub_clf = build_classifiers(enable_llm=False)
            print("[INFO] 子分類器已載入")
        except Exception as e:
            print(f"[WARN] 子分類器載入失敗（跳過）: {e}")

    if not args.no_llm:
        try:
            llm = LLMExtractor119()
            print(f"[INFO] LLM 已載入（backend={llm.backend}）")
        except Exception as e:
            print(f"[WARN] LLM 載入失敗（跳過）: {e}")

    engine = SopEngine119(
        io=CliDialogueIO(),
        main_classifier=main_clf,
        sub_classifiers=sub_clf,
        llm_extractor=llm,
        debug=args.debug,
    )
    engine.run()

    print("\n" + "=" * 60)
    print("【最終案件資訊】")
    print(_json.dumps(engine.case.to_dict(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _cli_main()
