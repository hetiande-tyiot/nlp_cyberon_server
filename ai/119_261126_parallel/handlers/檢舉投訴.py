"""
handlers/檢舉投訴.py
━━━━━━━━━━━━━━━━━━
119 SOP — 檢舉投訴。

地址確認後用關鍵詞定次案類。次案類是救護（態度、不送醫）就轉專人。
其餘次案類問事由和收尾；被動題不問。不派車。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from complaint_flow_119 import (
    CLOSING_LINE,
    COMPLAINT_FIXED_ANSWERS,
    COMPLAINT_QUESTIONS,
    MODE_CONDITIONAL,
    MODE_PASSIVE,
    RECORDED_LINE,
    RESCUE_TRANSFER_LINE,
    RESULT_RECORDED,
    SUB_RESCUE,
    email_from_answer,
    is_no_extra,
    normalize_complaint_value,
    reason_is_specific,
)

if TYPE_CHECKING:
    from sop_119_engine import SopEngine119


class ComplaintHandler:
    """檢舉投訴不進救護 registry，由引擎直接呼叫。"""

    def run(self, engine: "SopEngine119") -> None:
        engine._refresh_complaint_subcategory()
        if engine.case.sub_category == SUB_RESCUE:
            self._transfer_rescue(engine)

        for item in COMPLAINT_QUESTIONS:
            if engine.case.sub_category == SUB_RESCUE:
                self._transfer_rescue(engine)
            if item.mode == MODE_PASSIVE:
                continue
            if item.element == "事由":
                self._ask_reason(engine, item)
                continue
            if item.mode == MODE_CONDITIONAL and not (item.condition and item.condition(engine.case)):
                engine._debug_print(
                    f"skip_{item.stage}", {"前置條件不成立": item.condition_text},
                )
                continue
            if item.field == "caller_name":
                self._collect_name(engine, item.stage)
                continue
            if item.field == "complaint_extra":
                self._ask_extra(engine, item)
                continue
            if engine._is_field_filled(item.field):
                engine._debug_print(f"skip_{item.stage}", getattr(engine.case, item.field))
                continue
            engine._set_stage(item.stage)
            answer = engine._ask_and_extract(item.question)
            self._fill_if_empty(engine, item.field, answer)

        self._finish(engine)

    def _ask_reason(self, engine: "SopEngine119", item) -> None:
        if reason_is_specific(engine.case.complaint_reason):
            engine._debug_print("skip_檢舉投訴-事由", engine.case.complaint_reason)
        else:
            engine._set_stage(item.stage)
            answer = engine._ask_and_extract(item.question)
            if not reason_is_specific(engine.case.complaint_reason) and reason_is_specific(answer):
                with engine._case_lock:
                    engine.case.complaint_reason = answer.strip()
                engine._notify_case_update()
        engine._refresh_complaint_subcategory()
        if engine.case.sub_category == SUB_RESCUE:
            self._transfer_rescue(engine)

    def _collect_name(self, engine: "SopEngine119", stage: str) -> None:
        if engine.case.caller_name and engine.case.caller_contact:
            return
        engine._set_stage(stage)
        question = next(item.question for item in COMPLAINT_QUESTIONS if item.field == "caller_name")
        text = engine._ask_and_extract(question)
        name = engine.case.caller_name
        contact = engine.case.caller_contact
        if engine._llm and text.strip() and hasattr(engine._llm, "extract_caller_info"):
            try:
                info = engine._llm.extract_caller_info(question, text, include_address=False)
                name = info.get("caller_name") or name
                contact = info.get("caller_contact") or contact
            except Exception as exc:
                engine._debug_print("caller_info_error", exc)
        with engine._case_lock:
            engine.case.caller_name = name
        engine.set_caller_contact(contact)
        engine._notify_case_update()

    def _ask_extra(self, engine: "SopEngine119", item) -> None:
        engine._set_stage(item.stage)
        answer = engine._ask_and_extract(item.question)
        if is_no_extra(answer):
            if is_no_extra(engine.case.complaint_extra or ""):
                with engine._case_lock:
                    engine.case.complaint_extra = None
                engine._notify_case_update()
            return
        content = (engine.case.complaint_extra or answer or "").strip()
        if not content or is_no_extra(content):
            return
        if not engine.case.complaint_extra:
            with engine._case_lock:
                engine.case.complaint_extra = content
        engine._say(RECORDED_LINE)
        engine._notify_case_update()

    def _fill_if_empty(self, engine: "SopEngine119", field: str, answer: str) -> None:
        if engine._is_field_filled(field):
            return
        if field in COMPLAINT_FIXED_ANSWERS:
            value = normalize_complaint_value(field, answer)
        elif field == "caller_email":
            value = email_from_answer(answer)
        else:
            value = (answer or "").strip() or None
        if not value:
            return
        with engine._case_lock:
            setattr(engine.case, field, value)
        engine._notify_case_update()

    def _transfer_rescue(self, engine: "SopEngine119") -> None:
        engine._set_stage("檢舉投訴_transfer")
        engine._say(RESCUE_TRANSFER_LINE)
        engine._transfer_to_human("檢舉投訴-救護：要核對案件和人員")

    def _finish(self, engine: "SopEngine119") -> None:
        engine._say(CLOSING_LINE)
        with engine._case_lock:
            engine.case.result = RESULT_RECORDED
        engine._set_stage("completed")
        engine._notify_case_update()
        engine._emit({"type": "stopped", "result": RESULT_RECORDED})
