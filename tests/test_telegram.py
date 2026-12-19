"""텔레그램 봇 발송·답장 테스트 (네트워크 없이 가짜 API로 확인)."""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sokbo.category import RoomPrefs  # noqa: E402
from sokbo.pipeline import Message  # noqa: E402
from sokbo.telegram_bot import (TelegramAPI, TelegramError, TelegramSender, Responder,  # noqa: E402
                                UpdateListener, category_keyboard, parse_chat_ids)

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 7, 16, 30, tzinfo=KST)


def msg(core="○○ 발표", **kw):
    base = dict(kind="breaking", label="[속보]", core=core, source="연합뉴스", others=2,
                published=NOW, link="https://www.yna.co.kr/view/AKR1")
    base.update(kw)
    return Message(**base)


class FakeAPI:
    def __init__(self, errors=None):
        self.sent, self.answered, self.edited, self.errors = [], [], [], dict(errors or {})

    def send_message(self, chat_id, text, reply_markup=None, reply_to=None):
        err = self.errors.pop(str(chat_id), None)
        if err:
            raise err
        self.sent.append((str(chat_id), text, reply_markup))

    def answer_callback(self, cid, text=""):
        self.answered.append((cid, text))

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((chat_id, message_id, text, reply_markup))


def prefs():
    return RoomPrefs(Path(tempfile.mkdtemp()) / "room_prefs.json")


class SenderTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)

    def test_sends_render_to_every_chat(self):
        api = FakeAPI()
        s = TelegramSender(token="t", chat_id="111, -1002", api=api)
        s.send(msg())
        self.assertEqual([c for c, _, _ in api.sent], ["111", "-1002"])
        self.assertEqual(api.sent[0][1], msg().render())
        self.assertTrue(api.sent[0][1].startswith("[속보] ○○ 발표\n- 출처: 연합뉴스 외 2곳\n- 시각: 2026-12-07 16:30"))
        self.assertEqual(len(s.recent), 1)

    def test_parse_chat_ids(self):
        self.assertEqual(parse_chat_ids(" 1, @mychannel ,,"), ["1", "@mychannel"])
        self.assertEqual(parse_chat_ids([123]), ["123"])

    def test_per_chat_categories(self):
        p = prefs()
        p.set("tg:111", ["경제"])
        api = FakeAPI()
        s = TelegramSender(token="t", chat_id="111,222", api=api, prefs=p)
        s.send(msg(category="정치"))
        self.assertEqual([c for c, _, _ in api.sent], ["222"])
        s.send(msg(label="[긴급]", category="정치"))  # 긴급은 항상
        self.assertEqual([c for c, _, _ in api.sent], ["222", "111", "222"])

    def test_one_chat_fails_others_still_get_it(self):
        api = FakeAPI(errors={"111": TelegramError("sendMessage", 403, "bot was blocked by the user")})
        s = TelegramSender(token="t", chat_id="111,222", api=api)
        with self.assertRaises(RuntimeError):
            s.send(msg())
        self.assertEqual([c for c, _, _ in api.sent], ["222"])

    def test_group_migrated_to_supergroup(self):
        err = TelegramError("sendMessage", 400, "group chat was upgraded to a supergroup chat",
                            {"migrate_to_chat_id": -1009})
        api = FakeAPI(errors={"-5": err})
        s = TelegramSender(token="t", chat_id="-5", api=api)
        with self.assertLogs("sokbo.telegram", "WARNING"):
            s.send(msg())
        self.assertEqual(api.sent[0][0], "-1009")
        self.assertEqual(s.chat_ids, ["-1009"])

    def test_requires_keys(self):
        with self.assertRaises(ValueError):
            TelegramSender(token="t", chat_id="", api=FakeAPI())

    def test_build_senders_skips_without_keys(self):
        from sokbo.senders import build_senders
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t"}, clear=False):
            os.environ.pop("TELEGRAM_CHAT_ID", None)
            self.assertEqual(build_senders(["telegram"], Path(".")), [])
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1,2"}):
            [s] = build_senders(["telegram"], Path("."), prefs=prefs())
            self.assertIsInstance(s, TelegramSender)
            self.assertEqual(s.chat_ids, ["1", "2"])


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, body):
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(json.dumps(body).encode()))


class APITest(unittest.TestCase):
    def test_send_message_body(self):
        seen = []

        def fake_open(req, timeout):
            seen.append((req.full_url, json.loads(req.data)))
            return FakeResponse(json.dumps({"ok": True, "result": {"message_id": 1}}).encode())

        with mock.patch("urllib.request.urlopen", fake_open):
            TelegramAPI("TOKEN").send_message("123", "가" * 5000)
        url, body = seen[0]
        self.assertEqual(url, "https://api.telegram.org/botTOKEN/sendMessage")
        self.assertEqual(body["chat_id"], "123")
        self.assertEqual(len(body["text"]), 4096)
        self.assertTrue(body["disable_web_page_preview"])

    def test_retry_once_on_429(self):
        calls, slept = [], []

        def fake_open(req, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise http_error(429, {"ok": False, "error_code": 429, "description": "Too Many Requests",
                                       "parameters": {"retry_after": 3}})
            return FakeResponse(b'{"ok": true, "result": {}}')

        with mock.patch("urllib.request.urlopen", fake_open):
            TelegramAPI("T", sleep=slept.append).send_message("1", "x")
        self.assertEqual((len(calls), slept), (2, [3]))

    def test_error_carries_description(self):
        def fake_open(req, timeout):
            raise http_error(400, {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})

        with mock.patch("urllib.request.urlopen", fake_open):
            with self.assertRaises(TelegramError) as cm:
                TelegramAPI("T").send_message("1", "x")
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("chat not found", str(cm.exception))


class ResponderTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)

    def test_category_command_and_text(self):
        p = prefs()
        r = Responder(prefs=p)
        text, kb = r.on_text(111, "/category 정치 경제")
        self.assertIn("지금 받는 분야: 정치, 경제", text)
        self.assertEqual(p.get("tg:111"), ["정치", "경제"])
        r.on_text(111, "/category@sokbo_bot 경제")  # 하나면 켜고 끄기
        self.assertEqual(p.get("tg:111"), ["정치"])
        r.on_text(111, "분야 전체")
        self.assertEqual(p.get("tg:111"), [])
        text, _ = r.on_text(111, "/category 축구장")
        self.assertIn("모르는 분야", text)

    def test_keyboard_marks(self):
        kb = category_keyboard(["정치"])["inline_keyboard"]
        self.assertEqual(kb[0][0]["text"], "전체")
        flat = [b for row in kb[1:] for b in row]
        self.assertEqual(len(flat), 9)
        self.assertEqual(flat[0], {"text": "✅ 정치", "callback_data": "cat:정치"})
        self.assertTrue(all(len(b["callback_data"].encode()) <= 64 for b in flat))
        self.assertEqual(category_keyboard([])["inline_keyboard"][0][0]["text"], "✅ 전체")

    def test_recent_and_start(self):
        r = Responder(recent=lambda: [msg("첫째"), msg("둘째")], chat_ids=lambda: ["111"])
        text, _ = r.on_text(111, "/recent")
        self.assertTrue(text.startswith("[속보] 둘째"))
        self.assertIn("이 채팅으로 속보를 보내고", r.on_text(111, "/start")[0])
        self.assertIn("TELEGRAM_CHAT_ID=999", r.on_text(999, "/start")[0])
        self.assertIsNone(r.on_text(111, "안녕하세요"))


class ListenerTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)

    def test_command_reply_and_offset(self):
        api = FakeAPI()
        lis = UpdateListener(api, Responder(prefs=prefs(), chat_ids=lambda: ["-5"]))
        lis.handle({"update_id": 10, "message": {"chat": {"id": -5, "type": "group"}, "text": "/category 정치"}})
        self.assertEqual(lis.offset, 11)
        chat, text, kb = api.sent[0]
        self.assertEqual(chat, "-5")
        self.assertIn("정치", text)
        self.assertIn("inline_keyboard", kb)

    def test_group_chatter_ignored_private_gets_help(self):
        api = FakeAPI()
        lis = UpdateListener(api, Responder(chat_ids=lambda: ["-5", "7"]))
        lis.handle({"update_id": 1, "message": {"chat": {"id": -5, "type": "group"}, "text": "ㅋㅋ"}})
        self.assertEqual(api.sent, [])
        lis.handle({"update_id": 2, "message": {"chat": {"id": 7, "type": "private"}, "text": "ㅋㅋ"}})
        self.assertIn("/category", api.sent[0][1])

    def test_button_toggles_and_edits(self):
        api, p = FakeAPI(), prefs()
        lis = UpdateListener(api, Responder(prefs=p, chat_ids=lambda: ["111"]))
        lis.handle({"update_id": 3, "callback_query": {
            "id": "q1", "data": "cat:경제", "message": {"message_id": 42, "chat": {"id": 111}}}})
        self.assertEqual(p.get("tg:111"), ["경제"])
        self.assertEqual(api.answered[0][0], "q1")
        self.assertEqual(api.edited[0][:2], (111, 42))
        self.assertIn("✅ 경제", json.dumps(api.edited[0][3], ensure_ascii=False))

    def test_added_to_group_sends_welcome(self):
        api = FakeAPI()
        lis = UpdateListener(api, Responder(chat_ids=lambda: []))
        lis.handle({"update_id": 4, "my_chat_member": {
            "chat": {"id": -100123, "type": "supergroup", "title": "속보방"},
            "new_chat_member": {"status": "member"}}})
        self.assertIn("TELEGRAM_CHAT_ID=-100123", api.sent[0][1])


if __name__ == "__main__":
    unittest.main()
