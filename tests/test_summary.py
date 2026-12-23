"""/summary 시간대 해석·등록·발송 테스트 (네트워크 없이)."""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sokbo import delivery as dl  # noqa: E402
from sokbo import summary as sm  # noqa: E402
from sokbo.telegram_bot import HTML, Responder, UpdateListener  # noqa: E402
from tests.test_features import setup_bot  # noqa: E402
from tests.test_telegram import FakeAPI  # noqa: E402

SAID = "매일 9시부터 18시까지 속보기사 18시에 요약해줘"


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=dl.KST)


class ParseTest(unittest.TestCase):
    def test_daily(self):
        for said, want in {
            SAID: (540, 1080, 1080),
            "9-18 18": (540, 1080, 1080),
            "9~18시 19시": (540, 1080, 1140),
            "09:30-18:00 18:30": (570, 1080, 1110),
            "매일 오전 9시부터 오후 6시까지 속보기사 오후 7시에 요약해줘": (540, 1080, 1140),
            "매일 오후 1시부터 6시까지 속보 7시에 요약해줘": (780, 1080, 1140),
            "매일 밤 11시부터 아침 7시까지 기사 아침 8시 반에 요약해 줘": (1380, 420, 510),
            "매일 밤 11시부터 7시까지 속보 7시에 요약해줘": (1380, 420, 420),
            "매일 18시에 9시부터 18시까지 속보 요약해줘": (540, 1080, 1080),
            "매일 0시부터 24시까지 속보 자정에 요약해줘": (0, 0, 0),
            "매일 9시부터 18시까지 요약해줘": (540, 1080, 1080),
            "매일 9시부터 18시에 요약해줘": (540, 1080, 1080),
            "매일 정오부터 저녁 6시까지 속보 3건만 저녁 7시에 요약": (720, 1080, 1140),
            "매일 18시에 지난 9시간 요약해줘": (540, 1080, 1080),
        }.items():
            r = sm.parse(said)
            self.assertEqual((r.kind, r.ranges), ("add", [want]), said)

    def test_other_kinds(self):
        self.assertEqual(sm.parse("").kind, "show")
        for said in ("9-18", "9시부터 18시까지 요약해줘"):
            r = sm.parse(said)
            self.assertEqual((r.kind, r.ranges), ("now", [(540, 1080)]), said)
        self.assertEqual(sm.parse("오늘 9시부터 지금까지 요약해줘").ranges, [(540, None)])
        self.assertTrue(sm.parse("어제 9시부터 18시까지 요약해줘").yesterday)
        self.assertEqual((sm.parse("최근 3시간 요약해줘").kind, sm.parse("3시간").hours), ("now", 3))
        self.assertEqual(sm.parse("지금").kind, "now")
        self.assertEqual((sm.parse("8 20").kind, sm.parse("8 20").times), ("times", [480, 1200]))
        self.assertEqual(sm.parse("끄기").kind, "off")
        self.assertEqual(sm.parse("9시부터 18시까지 요약 취소해줘").ranges, [(540, 1080, None)])
        for said in ("9-25 18", "평일 9시부터 18시까지 18시에 요약해줘", "9시부터 요약해줘",
                     "9-12 12 13-18 18", "매일 요약해줘", "ㅁㄴㅇ"):
            self.assertEqual(sm.parse(said).kind, "error", said)

    def test_window(self):
        self.assertEqual(sm.window([540, 1080, 1080], at(23, 18)), (at(23, 9), at(23, 18)))
        self.assertEqual(sm.window([540, 1080, 480], at(23, 8)), (at(22, 9), at(22, 18)))
        self.assertEqual(sm.window([1320, 420, 480], at(23, 8)), (at(22, 22), at(23, 7)))
        self.assertEqual(sm.window([0, 0, 0], at(23, 0)), (at(22, 0), at(23, 0)))
        self.assertEqual(sm.now_window(540, 1080, at(23, 14)), (at(23, 9), at(23, 14)))
        self.assertEqual(sm.now_window(540, 1080, at(23, 8)), (at(22, 9), at(22, 18)))
        self.assertEqual(sm.now_window(540, 1080, at(23, 14), True), (at(22, 9), at(22, 18)))
        self.assertEqual(sm.due([0, 0, 1430], at(24, 0, 10)), at(23, 23, 50))   # 자정을 넘겨도 한 시간 안이면
        self.assertIsNone(sm.due([540, 1080, 1080], at(23, 17, 59)))

    def test_describe(self):
        self.assertEqual(sm.describe_item([540, 1080, 1080]), "매일 18시에 9시~18시 속보")
        self.assertEqual(sm.describe_item([1320, 420, 480]), "매일 8시에 전날 22시~당일 7시 속보")
        self.assertEqual(sm.describe_item([540, 1080, 480]), "매일 8시에 전날 9시~18시 속보")
        self.assertEqual(sm.describe_item([0, 0, 0]), "매일 0시에 전날 0시~24시 속보")
        self.assertEqual(sm.describe_item([0, 0, 480]), "매일 8시에 전날 0시~24시 속보")


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_DIGEST_HOURS", None)
        self.store, self.journal, self.prefs, self.pipe, self.api, self.sender, self.r = setup_bot()
        self.key = "digest:tg:111"

    def note(self, core, when):
        self.journal.record(core=core, source="연합뉴스", link="https://x.kr/1", published=when, verdict="sent",
                            reason="sent", detail="[속보]", chat_id="111", now=when)

    def test_register_and_send_only_that_window(self):
        self.r.on_text(111, "/summary 끄기")
        text, kb = self.r.on_text(111, SAID, free_text=True)
        self.assertIn("매일 18시에 9시~18시 속보", text)
        self.assertEqual(self.prefs.get(self.key), [[540, 1080, 1080]])
        self.note("새벽 소식", at(23, 8, 59))
        self.note("국회 예산안 통과", at(23, 9))
        self.note("서울 대설특보 발령", at(23, 17, 59).astimezone(timezone.utc))  # 서버가 UTC여도 맞게
        self.note("저녁 소식", at(23, 18))
        self.sender.tick(at(23, 17, 59))
        self.assertEqual(self.api.sent, [])
        self.sender.tick(at(23, 18, 1))
        self.sender.tick(at(23, 18, 2))
        self.assertEqual(len(self.api.sent), 1)
        text = self.api.sent[0][1]
        self.assertIn("12/23 09:00~18:00, 소식 2개 · 속보 2건", text)
        self.assertIn("국회 예산안 통과", text)
        self.assertIn("서울 대설특보 발령", text)
        self.sender.tick(at(24, 18))   # 다음 날도 보내고, 속보가 없으면 없다고 알린다
        self.assertIn("보낸 속보가 없어요", self.api.sent[-1][1])

    def test_add_keeps_others_and_times_keep_windows(self):
        self.r.on_text(111, "/summary@bot " + SAID)
        self.assertEqual(self.prefs.get(self.key), [8, [540, 1080, 1080], 20])
        self.r.on_text(111, "/summary 7 21")
        self.assertEqual(self.prefs.get(self.key), [7, [540, 1080, 1080], 21])
        self.r.on_text(111, "9시부터 18시까지 요약 취소해줘", free_text=True)
        self.assertEqual(self.prefs.get(self.key), [7, 21])
        self.assertIn("꺼져 있어요", self.r.on_text(111, "/digest 끄기")[0])   # 예전 이름도 동작
        self.assertEqual(self.prefs.get(self.key), [])

    def test_group_reply_and_button(self):
        api = FakeAPI()
        lis = UpdateListener(api, Responder(prefs=self.prefs, journal=self.journal, chat_ids=lambda: ["111"]))
        lis.bot_id = 999
        lis.handle({"update_id": 1, "message": {
            "message_id": 5, "chat": {"id": 111, "type": "supergroup"}, "text": SAID,
            "reply_to_message": {"from": {"id": 999}}}})
        self.assertIn("등록했어요", api.sent[0][1])
        data = [b[0]["callback_data"] for b in api.sent[0][2]["inline_keyboard"]]
        self.assertEqual(data, ["unsum:8", "unsum:540-1080-1080", "unsum:20"])
        for _ in range(2):   # 두 번 눌러도 다른 요약은 그대로
            lis.handle({"update_id": 2, "callback_query": {
                "id": "q", "data": "unsum:8", "message": {"message_id": 6, "chat": {"id": 111}}}})
        self.assertEqual(self.prefs.get(self.key), [[540, 1080, 1080], 20])

    def test_group_chatter_is_ignored(self):
        for said in ("회의록 요약해줘", "3시에 회의 요약 그만하고 밥 먹자", "기사 요약 9시부터 하자"):
            self.assertIsNone(self.r.on_text(111, said, free_text=True, use_llm=False), said)
        self.assertIsNone(self.prefs.get(self.key))
        self.assertIn("등록했어요", self.r.on_text(111, SAID, free_text=True, use_llm=False)[0])

    def test_long_summary_is_split(self):
        now = datetime.now(dl.KST)
        for i in range(60):
            self.journal.record(core=f"{i}번째 " + chr(0xAC00 + i * 97) * 30, source="연합뉴스",
                                link="https://x.kr/" + "a" * 60, published=now, verdict="sent", reason="sent",
                                detail="[속보]", chat_id="111", event_id=i + 1, now=now - timedelta(minutes=1))
        api = FakeAPI()
        lis = UpdateListener(api, Responder(prefs=self.prefs, journal=self.journal, chat_ids=lambda: ["111"]))
        lis.handle({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 111, "type": "private"},
                                                "text": "최근 3시간 속보 요약해줘"}})
        self.assertGreater(len(api.sent), 1)
        self.assertTrue(all(isinstance(t, HTML) and len(t) <= 4096 for _, t, _ in api.sent))
        self.assertIn("지난 3시간", api.sent[0][1])
        self.assertIn("59번째", api.sent[-1][1])


if __name__ == "__main__":
    unittest.main()
