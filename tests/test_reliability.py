"""속보가 조용히 사라지지 않는지: 재시작·판단 오류·발송 실패·방해 금지 대기열, 합친 말머리, 받는 목록에 없는 채팅."""

import os
import sys
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from sokbo import delivery as dl  # noqa: E402
from sokbo.classify import CONDITIONAL, NONE, SEND, classify  # noqa: E402
from sokbo.delivery import Delivery  # noqa: E402
from sokbo.journal import Journal  # noqa: E402
from sokbo.models import Article  # noqa: E402
from sokbo.store import Store  # noqa: E402
from sokbo.telegram_bot import Responder, TelegramError, TelegramSender, UpdateListener, retriable  # noqa: E402
from tests.test_telegram import FakeAPI, msg, prefs  # noqa: E402


def art(title, link):
    return Article(title=title, source="연합뉴스", link=link, published=datetime.now().astimezone(), priority=1)


class StoreAfterSendTest(unittest.TestCase):
    """기사는 판단·발송이 끝난 뒤에 '본 기사'로 기록한다."""

    def setUp(self):
        self.store = Store(":memory:")
        self.items = [art("[속보] 가", "https://a/1"), art("[속보] 나", "https://a/2")]
        self._orig = main.collect_new
        main.collect_new = lambda config, store: store.unseen(list(self.items))
        main._process_failures = 0

    def tearDown(self):
        main.collect_new = self._orig
        main._process_failures = 0

    def test_unseen_does_not_record(self):
        self.assertTrue(self.store.is_empty())
        self.assertEqual(len(self.store.unseen(self.items + self.items)), 2)  # 같은 배치 안 중복도 거른다
        self.assertEqual(len(self.store.unseen(self.items)), 2)               # 기록 전이라 다시 나온다
        self.store.mark_seen(self.items)
        self.assertEqual(self.store.unseen(self.items), [])
        self.assertFalse(self.store.is_empty())

    def test_process_error_keeps_articles_for_next_cycle(self):
        class Boom:
            def process(self, new):
                raise RuntimeError("database is locked")

        with self.assertRaises(RuntimeError):
            main.run_once({}, self.store, Boom(), [])
        self.assertEqual(len(self.store.unseen(self.items)), 2)  # 다음 주기에 다시 처리된다

    def test_gives_up_after_repeated_errors(self):
        class Boom:
            def process(self, new):
                raise RuntimeError("bad article")

        for _ in range(main.PROCESS_RETRY_MAX):
            with self.assertRaises(RuntimeError):
                main.run_once({}, self.store, Boom(), [])
        self.assertEqual(self.store.unseen(self.items), [])  # 같은 기사 때문에 계속 멈추지 않는다

    def test_success_marks_seen_after_send(self):
        sent = []

        class Pipe:
            def process(self, new):
                return ["m1"]

        class S:
            def send(self, m):
                self_unseen = store.unseen(items)  # 보내는 순간에는 아직 기록 전
                sent.append((m, len(self_unseen)))

        store, items = self.store, self.items
        self.assertEqual(main.run_once({}, store, Pipe(), [S()]), (2, 1))
        self.assertEqual(sent, [("m1", 2)])
        self.assertEqual(store.unseen(items), [])


class CombinedTagTest(unittest.TestCase):
    def test_combined_tags(self):
        for title, cat, core in [("[속보/종합] 코스피 2% 급락", SEND, "코스피 2% 급락"),
                                 ("[단독·속보] A씨 체포", SEND, "A씨 체포"),
                                 ("[속보·1보] 지진", SEND, "지진"),
                                 ("[속보 1보] 지진", SEND, "지진"),
                                 ("[단독/특징주] 삼성 상한가", CONDITIONAL, "삼성 상한가")]:
            c = classify(title)
            self.assertEqual((c.category, c.core), (cat, core), title)
        self.assertTrue(classify("[속보/종합] 코스피 급락").is_followup)

    def test_body_brackets_untouched(self):
        for title in ("(美·中) 정상회담", "[사고·사망] 화재"):  # 조각 하나라도 말머리가 아니면 본문 괄호
            c = classify(title)
            self.assertEqual((c.category, c.core), (NONE, title))


class RetryAPI(FakeAPI):
    def __init__(self, fail_times=0, error=None):
        super().__init__()
        self.fail_times, self.error = fail_times, error

    def send_message(self, chat_id, text, reply_markup=None, reply_to=None):
        if self.fail_times:
            self.fail_times -= 1
            raise self.error
        self.sent.append((str(chat_id), text, reply_markup))


def sender(api, chat="111"):
    db = os.path.join(tempfile.mkdtemp(), "t.db")
    journal, delivery = Journal(db), Delivery(db)
    return TelegramSender(token="t", chat_id=chat, api=api, prefs=prefs(), journal=journal, delivery=delivery)


class RetryTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)

    def test_network_error_retried(self):
        api = RetryAPI(1, urllib.error.URLError("timed out"))
        s = sender(api)
        s.send(msg())                       # 실패해도 예외로 끝내지 않고 대기열에 둔다
        self.assertEqual(api.sent, [])
        s.retry_failed(now=0)               # 아직 때가 아님
        self.assertEqual(api.sent, [])
        s.retry_failed(now=time.time() + 61)
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(api.sent[0][1], msg().render())
        reasons = [r[0] for r in s.journal.db.execute(
            "SELECT verdict || ':' || detail FROM decisions WHERE chat_id='111' ORDER BY id")]
        self.assertTrue(reasons[0].startswith("skip:잠시 뒤 다시 보냄"))
        self.assertIn("재전송", reasons[-1])
        self.assertTrue(reasons[-1].startswith("sent:"))
        self.assertEqual(s.delivery.due_retries(now=10 ** 10), [])  # 보냈으니 비었다

    def test_backoff_and_give_up(self):
        t0 = time.time()
        api = RetryAPI(100, TelegramError("sendMessage", 502, "Bad Gateway"))
        s = sender(api)
        s.send(msg())
        s.retry_failed(now=t0 + 61)                # 2번째 실패 → 2분 뒤
        self.assertEqual(s.delivery.due_retries(now=t0 + 62), [])
        self.assertEqual(len(s.delivery.due_retries(now=t0 + 61 + 121)), 1)
        self.assertEqual(s.delivery.due_retries(now=t0 + dl.RETRY_GIVE_UP + 10), [])  # 3시간 지나면 버린다

    def test_permanent_errors_not_retried(self):
        self.assertFalse(retriable(TelegramError("sendMessage", 403, "bot was blocked by the user")))
        self.assertFalse(retriable(TelegramError("sendMessage", 400, "chat not found")))
        self.assertTrue(retriable(TelegramError("sendMessage", 429, "Too Many Requests")))
        self.assertTrue(retriable(urllib.error.URLError("reset")))
        api = RetryAPI(1, TelegramError("sendMessage", 403, "bot was blocked by the user"))
        s = sender(api)
        with self.assertRaises(RuntimeError):
            s.send(msg())
        self.assertEqual(s.delivery.due_retries(now=10 ** 10), [])


class MigrateRetryTest(unittest.TestCase):
    def test_move_chat_moves_retry_queue(self):
        d = Delivery(os.path.join(tempfile.mkdtemp(), "t.db"))
        d.add_retry("-5", "[속보] 가", now=0)
        d.move_chat("-5", "-1005")
        self.assertEqual([r["chat_id"] for r in d.due_retries(now=100)], ["-1005"])


class QuietFlushTest(unittest.TestCase):
    def test_failed_flush_keeps_queue(self):
        api = RetryAPI(1, urllib.error.URLError("down"))
        s = sender(api)
        s.delivery.queue("111", "[속보] 밤사이 소식")
        night = datetime(2026, 12, 19, 3, tzinfo=dl.KST)
        noon = datetime(2026, 12, 19, 12, 30, tzinfo=dl.KST)
        s.prefs.set("quiet:tg:111", [23, 7])
        s.prefs.set("digest:tg:111", [])
        s.tick(night)                             # 방해 금지 중에는 보내지 않음
        self.assertEqual(s.delivery.peek("111")[0][1], "[속보] 밤사이 소식")
        s.tick(noon)                              # 보내다 실패 → 대기열에 남는다
        self.assertEqual(len(s.delivery.peek("111")), 1)
        s.tick(noon)                              # 다음 주기에 보내고 지운다
        self.assertIn("밤사이 소식", api.sent[-1][1])
        self.assertEqual(s.delivery.peek("111"), [])

    def test_chunk_rows(self):
        rows = [(i, "x" * 1500) for i in range(1, 6)]
        parts = dl.chunk_rows("head", rows)
        self.assertEqual([last for _, last in parts], [2, 4, 5])
        self.assertTrue(all(len(t) <= 4000 for t, _ in parts))


class UnregisteredChatTest(unittest.TestCase):
    def setUp(self):
        class LLM:
            calls = 0

            def chat(self, *a, **k):
                LLM.calls += 1
                return '{"action": "recent", "arg": ""}'

        self.LLM = LLM
        self.p = prefs()
        self.journal = Journal(":memory:")
        self.api = FakeAPI()
        self.lis = UpdateListener(self.api, Responder(prefs=self.p, chat_ids=lambda: ["111"], llm=LLM(),
                                                      journal=self.journal))

    def test_only_start_answered(self):
        self.lis.handle({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 7, "type": "private"},
                                                     "text": "최근 기사 보여줘"}})
        self.lis.handle({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 7, "type": "private"},
                                                     "text": "/exclude 손흥민"}})
        self.lis.handle({"update_id": 3, "message": {"message_id": 3, "chat": {"id": 7, "type": "private"},
                                                     "text": "아무 말이나 AI 불러줘"}})
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.LLM.calls, 0)
        self.assertIsNone(self.p.get("mute:tg:7"))
        self.lis.handle({"update_id": 4, "message": {"message_id": 4, "chat": {"id": 7, "type": "private"},
                                                     "text": "/start"}})
        self.assertIn("TELEGRAM_CHAT_ID=7", self.api.sent[-1][1])

    def test_buttons_ignored(self):
        self.lis.handle({"update_id": 1, "callback_query": {
            "id": "q", "data": "cat:경제", "message": {"message_id": 1, "chat": {"id": 7}}}})
        self.assertIsNone(self.p.get("tg:7"))
        self.assertEqual(self.api.answered, [("q", "")])

    def test_registered_still_works(self):
        self.lis.handle({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 111, "type": "private"},
                                                     "text": "/exclude 손흥민"}})
        self.assertEqual(self.p.get("mute:tg:111"), ["손흥민"])

    def test_feedback_view_only_this_chat(self):
        self.journal.add_feedback(chat_id="111", user_id="1", user_name="나", kind="duplicate", core="가 발표")
        self.journal.add_feedback(chat_id="-200", user_id="2", user_name="남", kind="duplicate", core="나 발표")
        text, _ = self.lis.responder.feedback_view("111")
        self.assertIn("가 발표", text)
        self.assertNotIn("나 발표", text)
        self.assertIn("중복 1건", text)


if __name__ == "__main__":
    unittest.main()
