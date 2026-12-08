"""카카오톡 봇 발송·답장 테스트 (네트워크 없이 가짜 API로 확인)."""

import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sokbo.kakao_bot import GatewayListener, KakaoBotSender, Responder, card  # noqa: E402
from sokbo.pipeline import Message  # noqa: E402
from sokbo.ws import decode_frame, encode_frame  # noqa: E402

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 7, 16, 30, tzinfo=KST)


def msg(core="○○ 발표", **kw):
    base = dict(kind="breaking", label="[속보]", core=core, source="연합뉴스", others=2,
                published=NOW, link="https://www.yna.co.kr/view/AKR1")
    base.update(kw)
    return Message(**base)


class FakeAPI:
    def __init__(self, fail_keys=()):
        self.sent, self.callbacks, self.fail_keys = [], [], set(fail_keys)

    def send_message(self, key, skill):
        if key in self.fail_keys:
            raise RuntimeError("fail")
        self.sent.append((key, skill))

    def callback(self, token, skill):
        self.callbacks.append((token, skill))


class CardTest(unittest.TestCase):
    def test_short_card(self):
        c = card(msg())["textCard"]
        self.assertEqual(c["title"], "[속보] ○○ 발표")
        self.assertEqual(c["description"], "연합뉴스 외 2곳 · 12-07 16:30")
        self.assertEqual(c["buttons"], [{"action": "webLink", "label": "기사 보기",
                                         "webLinkUrl": "https://www.yna.co.kr/view/AKR1"}])
        self.assertNotIn("http", c["title"] + c["description"])  # 심사 가이드: 본문에 URL 노출 금지

    def test_long_title_kept_in_description(self):
        core = "가" * 80
        c = card(msg(core))["textCard"]
        self.assertEqual(len(c["title"]), 50)
        self.assertTrue(c["title"].endswith("…"))
        self.assertTrue(c["description"].startswith(core))
        self.assertLessEqual(len(c["title"]) + len(c["description"]), 400)

    def test_correction(self):
        c = card(msg("사망 3명", kind="correction", label="[정정]", previous="사망 2명", others=0))["textCard"]
        self.assertIn("바뀐 내용: 사망 2명 → 사망 3명", c["description"])
        self.assertIn("연합뉴스 · 12-07 16:30", c["description"])


class SenderTest(unittest.TestCase):
    def test_sends_to_every_room(self):
        api = FakeAPI()
        s = KakaoBotSender(token="t", group_keys="g1, g2", api=api)
        s.send(msg())
        self.assertEqual([k for k, _ in api.sent], ["g1", "g2"])
        skill = api.sent[0][1]
        self.assertEqual(skill["version"], "2.0")
        self.assertIn("textCard", skill["template"]["outputs"][0])
        self.assertEqual(len(s.recent), 1)

    def test_failure_raises(self):
        s = KakaoBotSender(token="t", group_keys=["g1", "g2"], api=FakeAPI(fail_keys={"g2"}))
        with self.assertRaises(RuntimeError):
            s.send(msg())

    def test_requires_keys(self):
        with self.assertRaises(ValueError):
            KakaoBotSender(token="t", group_keys="")

    def test_skipped_without_keys(self):
        from sokbo.senders import build_senders
        os.environ.pop("KAKAO_BOT_TOKEN", None)
        os.environ.pop("KAKAO_BOT_GROUP_KEY", None)
        self.assertEqual(build_senders(["kakao"], Path(".")), [])


class ResponderTest(unittest.TestCase):
    def test_welcome_on_entrance(self):
        r = Responder().reply("ENTRANCE", {})
        c = r["template"]["outputs"][0]["textCard"]
        self.assertEqual({b["action"] for b in c["buttons"]}, {"guide", "message"})

    def test_help_on_mention(self):
        r = Responder().reply("MESSAGE_CREATE", {"content": ""})
        self.assertIn("최근 속보", r["template"]["outputs"][0]["simpleText"]["text"])

    def test_recent(self):
        items = [msg("첫째"), msg("둘째")]
        r = Responder(lambda: items).reply("MESSAGE_CREATE", {"content": "최근 속보"})
        titles = [o["textCard"]["title"] for o in r["template"]["outputs"]]
        self.assertEqual(titles, ["[속보] 둘째", "[속보] 첫째"])  # 최신 먼저

    def test_ignores_leave(self):
        self.assertIsNone(Responder().reply("LEAVE", {}))


class GatewayTest(unittest.TestCase):
    def test_dispatch_replies_with_callback_token(self):
        api, events = FakeAPI(), []
        g = GatewayListener("t", on_event=lambda t, d: events.append((t, d.get("botGroupKey"))), api=api)
        g.handle({"op": 0, "s": 7, "t": "MESSAGE_CREATE",
                  "d": {"content": "@속보봇", "botGroupKey": "bgk", "callbackToken": "cb"}})
        self.assertEqual(g.seq, 7)
        self.assertEqual(events, [("MESSAGE_CREATE", "bgk")])
        self.assertEqual(api.callbacks[0][0], "cb")

    def test_no_callback_token_no_reply(self):
        api = FakeAPI()
        GatewayListener("t", api=api).handle({"op": 0, "s": 1, "t": "LEAVE", "d": {"botGroupKey": "b"}})
        self.assertEqual(api.callbacks, [])


class WebSocketFrameTest(unittest.TestCase):
    def roundtrip(self, payload: bytes):
        raw = encode_frame(0x1, payload, mask_key=b"\x01\x02\x03\x04")
        buf = io.BytesIO(raw)
        fin, op, data = decode_frame(buf.read)
        self.assertTrue(fin)
        self.assertEqual(op, 0x1)
        self.assertEqual(data, payload)

    def test_small_and_medium(self):
        self.roundtrip(json.dumps({"op": 1}).encode())
        self.roundtrip(("속보" * 200).encode())  # 126 이상 → 2바이트 길이

    def test_masked(self):
        raw = encode_frame(0x1, b"abc", mask_key=b"\xff\xff\xff\xff")
        self.assertNotIn(b"abc", raw)


if __name__ == "__main__":
    unittest.main()
