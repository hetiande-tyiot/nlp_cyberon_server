"""
handlers/檢舉投訴通用.py
━━━━━━━━━━━━━━━━━━━━━━━━
119 SOP — 檢舉投訴（陳情）流程（使用者 11/25 決定的問法，題目在 complaint_flow_119）

1. 固定問投訴項目，從回答定次案類；救護、服勤紀律（投訴人員）直接轉真人。
2. 比照回報：一句「請您提供要投訴的內容，」接該次案類的項目，記進投訴內容；
   問句列的項目還沒講齊、報案人也還沒說完，就請他接著說（最多 3 次）。
3. 地址：前面講過就核對，沒講到才問（走既有地址流程，不講派車）。
4. 結尾照 xlsx J12：姓名聯繫方式 → E-MAIL → 需要回報後續 → 回覆方式 → 補充 → 結語。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from complaint_flow_119 import (
    ADDRESS_CONFIRMED_LINE,
    ADDRESS_QUESTIONS,
    CLOSING_LINE,
    CONTINUE_QUESTION,
    DETAIL_FIELDS,
    DETAIL_QUESTIONS,
    EMAIL_QUESTION,
    ITEM_QUESTION,
    MAX_CONTINUE,
    NAME_CONTACT_QUESTION,
    NEED_REPLY_QUESTION,
    REPLY_METHOD_QUESTION,
    RESULT,
    SUB_OTHER,
    SUPPLEMENT_ACK,
    SUPPLEMENT_QUESTION,
    TRANSFER_SUBS,
    match_complaint_subcategory,
    spoken_email,
)

if TYPE_CHECKING:
    from sop_119_engine import SopEngine119


_NOTHING_MORE = frozenset({
    "沒有", "沒有了", "沒了", "就這樣", "就這樣了", "講完了", "我講完了", "說完了", "以上", "沒有其他",
    "好", "嗯", "對", "沒", "無",
})


def _is_nothing_more(answer: str) -> bool:
    """接著說時只回「沒有了」「就這樣」這類話：表示講完了，這句不記進投訴內容。"""
    import re

    core = re.sub(r"[\s，。,.！!？?、～~]|^(嗯|呃|喔|啊)+|(喔|啦|啊|耶|了啦)$", "", answer or "")
    if not core or core in _NOTHING_MORE:
        return True
    # 「大概這樣」「差不多就這樣」「應該沒有了」這種短句也算（11/25 912 實測「呃，大概這樣。」被記進內容）
    return len(core) <= 8 and any(p in core for p in ("這樣", "沒有了", "沒了", "講完", "說完", "以上"))


class JianJuTouSuGenericHandler:
    """檢舉投訴大類流程（不登記於子類 registry）。"""

    def run(self, engine: "SopEngine119") -> None:
        self._settle_subcategory(engine)
        if engine.case.sub_category in TRANSFER_SUBS:
            engine._transfer_to_human(f"檢舉投訴-{engine.case.sub_category}：投訴人員，直接轉人工")
        self._ask_detail(engine)
        self._collect_address(engine)

        engine._set_stage("檢舉投訴_summary_confirm")
        engine._update_case_summary()
        engine._notify_case_update()

        self._collect_caller_info(engine)
        self._ask_reply(engine)
        self._ask_supplement(engine)

        engine._say(CLOSING_LINE)
        with engine._case_lock:
            engine.case.result = RESULT
        engine._set_stage("completed")
        engine._notify_case_update()
        engine._emit({"type": "stopped", "result": RESULT})

    # ── 1. 投訴項目 → 次案類 ──────────────────────────────────────────────────

    def _settle_subcategory(self, engine: "SopEngine119") -> None:
        engine._set_stage("檢舉投訴_item")
        answer = engine._ask_and_extract(ITEM_QUESTION)
        sub, keyword = match_complaint_subcategory(answer)
        source = "item_answer"
        if not sub:
            # 回答沒講到項目，看前面講過的話（例如開頭就說「我要檢舉有人放鞭炮」）
            sub, keyword = match_complaint_subcategory(engine.case.classifier_caller_text())
            source = "caller_history"
        if not sub:
            sub, source = SUB_OTHER, "default"
        engine._debug_print("complaint_subcategory", {"sub": sub, "keyword": keyword, "source": source})
        with engine._case_lock:
            engine.case.sub_category = sub
            engine.case.sub_conf = 1.0 if keyword else None
            engine.case.suspected_sub_category = sub if keyword else None
        engine._emit_classification(
            main=engine.case.main_category,
            main_conf=engine.case.main_conf,
            sub=sub,
            sub_conf=engine.case.sub_conf,
            sub_source="hard_rule" if keyword else None,
        )
        engine._notify_case_update()

    # ── 2. 投訴內容（比照回報）────────────────────────────────────────────────

    def _ask_detail(self, engine: "SopEngine119") -> None:
        from sop_utils_119 import is_usable_address

        sub = engine.case.sub_category
        question = DETAIL_QUESTIONS.get(sub, DETAIL_QUESTIONS[SUB_OTHER])
        fields = DETAIL_FIELDS.get(sub, ())
        engine._set_stage("檢舉投訴_content")
        answer = engine._ask_and_extract(question)
        engine._append_complaint_content(answer)

        engine._set_stage("檢舉投訴_continue")
        # 比照回報，至少再問一次「請您接著說」，避免報案人還沒講完就被截斷（使用者 11/25 決定）；
        # 之後問句列的項目還沒講齊、報案人也還沒說完，才再請他接著說（總共最多 MAX_CONTINUE 次）
        for asked in range(MAX_CONTINUE):
            if asked:
                items_done = is_usable_address(engine.case.address) and all(
                    engine._is_field_filled(field) for field in fields
                )
                if items_done or self._caller_finished(engine, question, answer):
                    break
            question = CONTINUE_QUESTION
            answer = engine._ask_and_extract(question)
            if _is_nothing_more(answer):
                break
            engine._append_complaint_content(answer)

    def _caller_finished(self, engine: "SopEngine119", question: str, answer: str) -> bool:
        """報案人表示說完了（「沒有了」「就這樣」）。沒有 LLM 時當作說完，不追問。"""
        if engine._llm is None:
            return True
        try:
            return engine._llm.extract_report_finished(question, answer)
        except Exception as exc:
            engine._debug_print("complaint_finished_error", exc)
            return True

    # ── 3. 地址 ──────────────────────────────────────────────────────────────

    def _collect_address(self, engine: "SopEngine119") -> None:
        if engine._should_skip_address_flow():
            return
        engine._run_address_flow(
            stage_ask="檢舉投訴_location",
            stage_confirm="檢舉投訴_location_confirm",
            dispatch_line=ADDRESS_CONFIRMED_LINE,
            ask_questions=ADDRESS_QUESTIONS,
        )

    # ── 4. 報案人資訊、回覆、補充 ─────────────────────────────────────────────

    def _collect_caller_info(self, engine: "SopEngine119") -> None:
        engine._set_stage("檢舉投訴_caller_info")
        text = engine._ask_and_extract(NAME_CONTACT_QUESTION)
        caller_name = engine.case.caller_name
        caller_contact = engine.case.caller_contact
        if engine._llm and text.strip():
            try:
                ci = engine._llm.extract_caller_info(NAME_CONTACT_QUESTION, text, include_address=False)
                caller_name = ci.get("caller_name") or caller_name
                caller_contact = ci.get("caller_contact") or caller_contact
                engine._debug_print("caller_info", ci)
            except Exception as e:
                engine._debug_print("caller_info_error", e)
        with engine._case_lock:
            engine.case.caller_name = caller_name
        engine.set_caller_contact(caller_contact)
        engine._notify_case_update()

        engine._set_stage("檢舉投訴_email")
        self._apply_spoken_email(engine, engine._ask_and_extract(EMAIL_QUESTION))

    def _apply_spoken_email(self, engine: "SopEngine119", answer: str) -> None:
        """報案人唸了信箱（有講小老鼠、@）就用規則轉出來的寫法，蓋掉 LLM 抽的；後面改口也照新的。"""
        email = spoken_email(answer)
        if not email:
            return
        engine._debug_print("complaint_spoken_email", {"answer": answer, "email": email})
        with engine._case_lock:
            engine.case.caller_email = email
        engine._notify_case_update()

    def _ask_reply(self, engine: "SopEngine119") -> None:
        from sop_utils_119 import parse_yes_no_for_question

        engine._set_stage("檢舉投訴_need_reply")
        # 聽不出要不要回覆就再問一次（11/25 912 實測 STT 只聽到「他們。」）
        need = None
        for _ in range(2):
            answer = engine._ask_and_extract(NEED_REPLY_QUESTION)
            self._apply_spoken_email(engine, answer)
            need = engine.case.need_reply
            if need is None:
                yes_no = parse_yes_no_for_question(NEED_REPLY_QUESTION, answer)
                if yes_no is not None:
                    need = "是" if yes_no else "否"
                    with engine._case_lock:
                        engine.case.need_reply = need
                    engine._notify_case_update()
            if need is not None:
                break
        if need != "是" or engine._is_field_filled("reply_method"):
            return
        engine._set_stage("檢舉投訴_reply_method")
        self._apply_spoken_email(engine, engine._ask_and_extract(REPLY_METHOD_QUESTION))

    def _ask_supplement(self, engine: "SopEngine119") -> None:
        from sop_utils_119 import parse_yes_no_for_question

        engine._set_stage("檢舉投訴_supplement")
        answer = engine._ask_and_extract(SUPPLEMENT_QUESTION)
        self._apply_spoken_email(engine, answer)  # 例如「信箱錯了，是…小老鼠…」
        if not answer.strip():
            return
        # 只回「沒有」「不用了，謝謝」就是沒有補充；其他內容照原話記下來
        # （「沒有別的，就是他們每天放到半夜」這種長句照樣記）
        yes_no = parse_yes_no_for_question(SUPPLEMENT_QUESTION, answer)
        if yes_no is False and len(answer.strip()) <= 12:
            return
        if yes_no is True and len(answer.strip()) <= 3:
            # 只回「有」，請他說
            answer = engine._ask_and_extract(CONTINUE_QUESTION)
        with engine._case_lock:
            current = (engine.case.complaint_supplement or "").strip()
            engine.case.complaint_supplement = f"{current}\n{answer.strip()}" if current else answer.strip()
        engine._notify_case_update()
        engine._say(SUPPLEMENT_ACK)
