"""
檢舉投訴流程（使用者 11/25 決定的問法，題目在 complaint_flow_119）。

- 講到檢舉、投訴、陳情就直接判檢舉投訴，不叫主案類模型。
- 判定後固定問投訴項目，從回答定次案類。
- 次案類的問題比照回報：一句「請您提供要投訴的內容，」接上該次案類的項目，沒講完請他接著說。
- 救護、服勤紀律（投訴人員）不問，直接轉真人。
- 結尾照 xlsx J12：姓名聯繫方式 → E-MAIL → 需要回報後續 → 回覆方式 → 補充 → 結語。

LLM 是假的：每一句要抽出什麼，由測試事先指定。地址流程在這裡跳過（_address_locked），不打地址 API。
"""

from __future__ import annotations

import unittest

from complaint_flow_119 import (
    CLOSING_LINE,
    CONTINUE_QUESTION,
    DETAIL_QUESTIONS,
    EMAIL_QUESTION,
    ITEM_QUESTION,
    NAME_CONTACT_QUESTION,
    NEED_REPLY_QUESTION,
    REPLY_METHOD_QUESTION,
    RESULT,
    SUPPLEMENT_ACK,
    SUPPLEMENT_QUESTION,
    has_complaint_keyword,
    match_complaint_subcategory,
)
from sop_119_engine import TRANSFER_LINE, DialogueIO, SopEngine119


class ScriptedIO(DialogueIO):
    def __init__(self, answers: list[str]):
        self.answers = list(answers)
        self.messages: list[str] = []

    def say(self, text: str) -> None:
        self.messages.append(text)

    def hear_text(self) -> str:
        if not self.answers:
            raise AssertionError(f"測試回答已用盡，最後一句是：{self.messages[-1]}")
        return self.answers.pop(0)


class FakeLLM:
    def __init__(self, extracted: dict[str, dict], finished: tuple[str, ...] = ()):
        self.extracted = extracted
        self.finished = set(finished)

    def extract_general_fields(self, caller_text, question=None, **_kwargs) -> dict:
        return dict(self.extracted.get((caller_text or "").strip(), {}))

    def extract_caller_info(self, question, text, include_address=False):
        return dict(self.extracted.get((text or "").strip(), {}))

    def extract_report_finished(self, question, caller_text) -> bool:
        return (caller_text or "").strip() in self.finished

    def generate_summary(self, transcript_texts, filled_fields):
        return "檢舉投訴測試摘要"


class FakeMainClf:
    def __init__(self):
        self.calls: list[str] = []

    def predict(self, text: str):
        self.calls.append(text)
        return {"main_category": "救護", "main_conf": 0.99, "main_probs": {"救護": 0.99, "火警": 0.01}}


def _run(steps: list[tuple[str, dict]], finished: tuple[str, ...] = ()):
    io = ScriptedIO([answer for answer, _ in steps])
    llm = FakeLLM({answer: fields for answer, fields in steps}, finished)
    clf = FakeMainClf()
    engine = SopEngine119(io=io, main_classifier=clf, llm_extractor=llm)  # type: ignore[arg-type]
    engine._address_locked = True  # 不跑地址流程
    engine.run()
    return engine, io, clf


CLOSING_STEPS = [
    ("王小明 0912345678", {"caller_name": "王小明", "caller_contact": "0912345678"}),
    ("abc@gmail.com", {"caller_email": "abc@gmail.com"}),
]


class KeywordTests(unittest.TestCase):
    def test_main_keywords(self) -> None:
        for text in ("我要檢舉", "我要投訴", "我要檢舉投訴", "我想陳情一下", "我要抱怨你們"):
            with self.subTest(text=text):
                self.assertTrue(has_complaint_keyword(text))
        for text in ("叫他都沒有反應", "我不是要檢舉，是有人昏倒", "有人受傷"):
            with self.subTest(text=text):
                self.assertIsNone(has_complaint_keyword(text))

    def test_subcategory_from_item_answer(self) -> None:
        cases = {
            "煙花爆竹": "爆竹煙火",
            "隔壁一直在放鞭炮": "爆竹煙火",
            "瓦斯罐": "液化石油氣鋼瓶",
            "騎樓放了很多桶裝瓦斯": "液化石油氣鋼瓶",
            "消防安全": "消防安全",
            "逃生通道堆雜物": "消防安全",
            "救護人員態度很差": "救護",
            "消防人員態度很差": "服勤紀律",
            "有人囤汽油": "危險物品",
        }
        for text, sub in cases.items():
            with self.subTest(text=text):
                self.assertEqual(match_complaint_subcategory(text)[0], sub)
        self.assertEqual(match_complaint_subcategory("我也不知道怎麼說"), (None, None))


class ComplaintFlowTests(unittest.TestCase):
    def test_fireworks_full_flow(self) -> None:
        steps = [
            ("我要檢舉", {}),
            ("煙花爆竹", {}),
            ("在板橋區文化路一段100號，現在還在放", {
                "address": "板橋區文化路一段100號", "complaint_ongoing": "仍在進行",
            }),
            ("沒有了", {}),
            *CLOSING_STEPS,
            ("不用", {"need_reply": "否"}),
            ("沒有了", {}),
        ]
        engine, io, clf = _run(steps)
        self.assertEqual(clf.calls, [])  # 關鍵詞判定，不叫主案類模型
        self.assertEqual(engine.case.main_category, "檢舉投訴")
        self.assertEqual(engine.case.sub_category, "爆竹煙火")
        self.assertEqual(io.messages[1:], [
            ITEM_QUESTION,
            DETAIL_QUESTIONS["爆竹煙火"],
            CONTINUE_QUESTION,
            NAME_CONTACT_QUESTION,
            EMAIL_QUESTION,
            NEED_REPLY_QUESTION,
            SUPPLEMENT_QUESTION,
            CLOSING_LINE,
        ])
        self.assertEqual(engine.case.complaint_content, "在板橋區文化路一段100號，現在還在放")
        self.assertEqual(engine.case.complaint_ongoing, "仍在進行")
        self.assertEqual(engine.case.caller_email, "abc@gmail.com")
        self.assertEqual(engine.case.need_reply, "否")
        self.assertEqual(engine.case.result, RESULT)

    def test_lpg_asks_continue_until_items_given_and_reply_method(self) -> None:
        steps = [
            ("我要投訴", {}),
            ("瓦斯罐", {}),
            ("中和區中山路二段50號有一間瓦斯行", {"address": "中和區中山路二段50號"}),
            ("叫大順瓦斯行，瓦斯桶都放在騎樓", {
                "complaint_place_name": "大順瓦斯行", "cylinder_location": "店外",
            }),
            *CLOSING_STEPS,
            ("要", {"need_reply": "是"}),
            ("電話", {"reply_method": "電話"}),
            ("他們晚上也會堆在人行道上", {}),
        ]
        engine, io, _clf = _run(steps)
        self.assertEqual(engine.case.sub_category, "液化石油氣鋼瓶")
        self.assertEqual(io.messages[1:], [
            ITEM_QUESTION,
            DETAIL_QUESTIONS["液化石油氣鋼瓶"],
            CONTINUE_QUESTION,
            NAME_CONTACT_QUESTION,
            EMAIL_QUESTION,
            NEED_REPLY_QUESTION,
            REPLY_METHOD_QUESTION,
            SUPPLEMENT_QUESTION,
            SUPPLEMENT_ACK,
            CLOSING_LINE,
        ])
        self.assertEqual(
            engine.case.complaint_content,
            "中和區中山路二段50號有一間瓦斯行\n叫大順瓦斯行，瓦斯桶都放在騎樓",
        )
        self.assertEqual(engine.case.reply_method, "電話")
        self.assertEqual(engine.case.complaint_supplement, "他們晚上也會堆在人行道上")

    def test_fire_safety_stops_when_caller_finished(self) -> None:
        steps = [
            ("我要檢舉投訴", {}),
            ("消防安全", {}),
            ("我們大樓的逃生梯都堆滿雜物", {}),
            ("就這樣", {}),
            *CLOSING_STEPS,
            ("不需要", {"need_reply": "否"}),
            ("沒有", {}),
        ]
        engine, io, _clf = _run(steps, finished=("就這樣",))
        self.assertEqual(engine.case.sub_category, "消防安全")
        self.assertEqual(io.messages[1:4], [
            ITEM_QUESTION, DETAIL_QUESTIONS["消防安全"], CONTINUE_QUESTION,
        ])
        self.assertEqual(io.messages[4], NAME_CONTACT_QUESTION)

    def test_staff_complaint_transfers_without_asking(self) -> None:
        for answer in ("救護人員態度很差", "消防人員態度很差"):
            with self.subTest(answer=answer):
                engine, io, _clf = _run([("我要投訴", {}), (answer, {})])
                self.assertEqual(io.messages[1:], [ITEM_QUESTION, TRANSFER_LINE])
                self.assertEqual(engine.case.result, "human_transfer")

    def test_item_from_first_sentence_when_answer_unclear(self) -> None:
        steps = [
            ("我要檢舉有人在賣鞭炮", {}),
            ("就是那個", {}),
            ("三重區正義北路10號", {"address": "三重區正義北路10號", "complaint_ongoing": "不確定"}),
            ("就這樣", {}),
            *CLOSING_STEPS,
            ("不用", {"need_reply": "否"}),
            ("沒有", {}),
        ]
        engine, io, _clf = _run(steps)
        self.assertEqual(engine.case.sub_category, "爆竹煙火")

    def test_phone_number_is_not_reply_method(self) -> None:
        # 11/25 實測：回答姓名及聯繫方式時講「電話0912…」被抽成要用電話回覆
        steps = [
            ("我要檢舉", {}),
            ("煙花爆竹", {}),
            ("三重區重新路四段100號，還在放", {"address": "三重區重新路四段100號", "complaint_ongoing": "仍在進行"}),
            ("沒有", {}),
            ("我姓陳，電話0912345678", {
                "caller_name": "陳", "caller_contact": "0912345678",
                "reply_method": "電話", "need_reply": "是",
            }),
            ("沒有", {}),
            ("不用", {"need_reply": "否"}),
            ("沒有了", {}),
        ]
        engine, io, _clf = _run(steps)
        self.assertEqual(engine.case.need_reply, "否")
        self.assertIsNone(engine.case.reply_method)
        self.assertNotIn(REPLY_METHOD_QUESTION, io.messages)

    def test_spoken_email_from_real_calls(self) -> None:
        # 11/25 912 實測兩通，LLM 記成 AP638NTPC@TW、AK8638@NTPTW
        from complaint_flow_119 import spoken_email

        self.assertEqual(spoken_email("AP638 小老鼠N T PC點點T W。"), "ap638@ntpc.tw")
        self.assertEqual(spoken_email("A.K.863八小老鼠N T PC點點T W。"), "ak8638@ntpc.tw")
        self.assertEqual(spoken_email("kate at gmail dot com"), "kate@gmail.com")
        self.assertIsNone(spoken_email("嗯，沒有。"))
        # 18:36 實測：「。」是 STT 的斷句、@ 講了兩次、.tw 前的點沒聽到
        self.assertEqual(spoken_email("T L L。Y A N。AT GMAIL小老鼠。.COM打T W。"), "tllyan@gmail.com.tw")

    def test_email_corrected_in_supplement(self) -> None:
        steps = [
            ("我要投訴", {}),
            ("消防安全", {}),
            ("板橋區中山路1段161號8樓，廚房沒有設備，叫板橋瓦斯行", {
                "address": "板橋區中山路1段161號8樓", "complaint_place_name": "板橋瓦斯行",
            }),
            ("沒有了", {}),
            ("吳先生，0933777989", {"caller_name": "吳先生", "caller_contact": "0933777989"}),
            ("A.K.863小老鼠N T PC點點T W。", {"caller_email": "AK863@NTPTW"}),
            ("不用", {"need_reply": "否"}),
            ("信箱錯了，A K863 八小老鼠N T PC點點T W。", {}),
        ]
        engine, io, _clf = _run(steps)
        self.assertEqual(engine.case.caller_email, "ak8638@ntpc.tw")

    def test_unclear_need_reply_asked_again_and_null_string_ignored(self) -> None:
        # 11/25 912 實測：回答「他們。」沒記到要不要回覆；場所名稱被記成字串 null
        steps = [
            ("我要檢舉", {}),
            ("瓦斯行", {}),
            ("淡水區中山路188號樓下的瓦斯行，瓦斯放在外面", {
                "address": "淡水區中山路188號", "cylinder_location": "店外",
                "complaint_place_name": "null",
            }),
            ("沒有了", {}),
            ("123456", {"caller_contact": "123456"}),
            ("沒有", {}),
            ("他們。", {}),
            ("不用", {"need_reply": "否"}),
            ("沒有", {}),
        ]
        engine, io, _clf = _run(steps, finished=("沒有了",))
        self.assertIsNone(engine.case.complaint_place_name)
        self.assertEqual(io.messages.count(NEED_REPLY_QUESTION), 2)
        self.assertEqual(engine.case.need_reply, "否")

    def test_complaint_fields_only_written_for_complaint(self) -> None:
        engine = SopEngine119(io=ScriptedIO([]), llm_extractor=None)
        engine.case.main_category = "救護"
        engine._apply_extracted_fields({"need_reply": "是", "caller_email": "a@b.c"})
        self.assertIsNone(engine.case.need_reply)
        self.assertIsNone(engine.case.caller_email)


if __name__ == "__main__":
    unittest.main()
