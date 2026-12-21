"""받지 않을 키워드(주제) 기능 테스트 (네트워크 없이 가짜 LLM·API로 확인)."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sokbo.category import RoomPrefs  # noqa: E402
from sokbo.kakao_bot import KakaoBotSender  # noqa: E402
from sokbo.kakao_bot import Responder as KakaoResponder  # noqa: E402
from sokbo.mute import MuteFilter, MuteList, parse_intent, parse_keywords, rule_intent  # noqa: E402
from sokbo.telegram_bot import Responder, TelegramSender, UpdateListener  # noqa: E402
from tests.test_telegram import FakeAPI, msg  # noqa: E402


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def chat(self, system, user, max_tokens=20):
        self.calls.append(user)
        return self.answer(user) if callable(self.answer) else self.answer


def prefs():
    return RoomPrefs(Path(tempfile.mkdtemp()) / "room_prefs.json")


class RuleTest(unittest.TestCase):
    def test_sentences(self):
        cases = {
            "이스라엘 소식은 이제 그만": ("add", ["이스라엘"]),
            "손흥민 관련 뉴스 빼줘": ("add", ["손흥민"]),
            "이재명 관련 속보는 더 이상 보내지 마": ("add", ["이재명"]),
            "손흥민 다시 받을래": ("remove", ["손흥민"]),
            "이스라엘 제외 풀어줘": ("remove", ["이스라엘"]),
        }
        for text, want in cases.items():
            self.assertEqual(rule_intent(text), want, text)
        for text in ("안녕", "오늘 날씨 어때", "최근 속보 보여줘"):
            self.assertIsNone(rule_intent(text), text)

    def test_parse_keywords(self):
        self.assertEqual(parse_keywords(" 손흥민, 이스라엘 가자 "), ["손흥민", "이스라엘 가자"])
        self.assertEqual(parse_keywords("손흥민 이스라엘 손흥민"), ["손흥민", "이스라엘"])

    def test_llm_intent_first_then_rules(self):
        llm = FakeLLM('{"action": "add", "keywords": ["가상화폐", "비트코인"]}')
        self.assertEqual(parse_intent("코인 얘기 지겨워", llm), ("add", ["가상화폐", "비트코인"]))
        self.assertIsNone(parse_intent("손흥민 소식 그만", FakeLLM('{"action": "none", "keywords": []}')))
        self.assertEqual(parse_intent("손흥민 소식 그만", FakeLLM(None)), ("add", ["손흥민"]))  # LLM 실패 → 규칙


class FilterTest(unittest.TestCase):
    def test_literal_ignores_space_and_case(self):
        f = MuteFilter()
        self.assertEqual(f.blocked("[속보] 손 흥민, 리그 10호골", ["손흥민"]), "손흥민")
        self.assertEqual(f.blocked("OpenAI 새 모델 공개", ["openai"]), "openai")
        self.assertIsNone(f.blocked("코스피 2% 상승", ["손흥민"]))
        self.assertIsNone(f.blocked("코스피 2% 상승", []))

    def test_llm_topic_match_is_cached(self):
        llm = FakeLLM('{"topic": "이스라엘"}')
        f = MuteFilter(llm)
        self.assertEqual(f.blocked("네타냐후, 가자 휴전안 거부", ["이스라엘"]), "이스라엘")
        self.assertEqual(f.blocked("네타냐후, 가자 휴전안 거부", ["이스라엘"]), "이스라엘")
        self.assertEqual(len(llm.calls), 1)

    def test_llm_failure_sends(self):
        f = MuteFilter(FakeLLM(None))
        self.assertIsNone(f.blocked("네타냐후, 가자 휴전안 거부", ["이스라엘"]))
        f = MuteFilter(FakeLLM('{"topic": null}'))
        self.assertIsNone(f.blocked("코스피 상승", ["이스라엘"]))

    def test_mutelist_add_remove(self):
        m = MuteList(prefs())
        self.assertEqual(m.add("tg:1", ["손흥민", "이스라엘"]), ["손흥민", "이스라엘"])
        self.assertEqual(m.add("tg:1", ["손 흥민"]), [])
        self.assertEqual(m.remove("tg:1", ["손흥민"]), ["손흥민"])
        self.assertEqual(m.get("tg:1"), ["이스라엘"])
        self.assertEqual(m.remove("tg:1", ["전체"]), ["이스라엘"])
        self.assertEqual(m.get("tg:1"), [])
        self.assertEqual(m.get("tg:2"), [])


class TelegramMuteTest(unittest.TestCase):
    def test_sender_skips_muted_chat_only(self):
        p, api = prefs(), FakeAPI()
        MuteList(p).add("tg:111", ["손흥민"])
        s = TelegramSender(token="t", chat_id="111,222", api=api, prefs=p)
        s.send(msg("손흥민, 리그 10호골"))
        self.assertEqual([c for c, _, _ in api.sent], ["222"])

    def test_commands(self):
        p = prefs()
        r = Responder(prefs=p)
        text, kb = r.on_text(1, "/exclude 손흥민, 이스라엘")
        self.assertIn("보내지 않을게요", text)
        self.assertEqual(MuteList(p).get("tg:1"), ["손흥민", "이스라엘"])
        self.assertEqual(kb["inline_keyboard"][0][0]["callback_data"], "unmute:0")
        text, _ = r.on_text(1, "/include 손흥민")
        self.assertIn("다시 보내", text)
        self.assertEqual(MuteList(p).get("tg:1"), ["이스라엘"])
        r.on_text(1, "제외 코인")
        r.on_text(1, "제외해제 이스라엘")
        self.assertEqual(MuteList(p).get("tg:1"), ["코인"])
        self.assertIn("코인", r.on_text(1, "/exclude")[0])

    def test_free_text_only_when_allowed(self):
        p = prefs()
        r = Responder(prefs=p)
        self.assertIsNone(r.on_text(1, "손흥민 소식 그만"))           # 그룹 잡담은 무시
        self.assertIn("보내지 않을게요", r.on_text(1, "손흥민 소식 그만", free_text=True)[0])
        self.assertEqual(MuteList(p).get("tg:1"), ["손흥민"])

    def test_listener_private_group_and_button(self):
        p, api = prefs(), FakeAPI()
        lis = UpdateListener(api, Responder(prefs=p, chat_ids=lambda: ["5", "-7"]))
        lis.username, lis.bot_id = "sokbo_bot", 999
        lis.handle({"update_id": 1, "message": {"chat": {"id": 5, "type": "private"}, "text": "트럼프 소식 그만"}})
        lis.handle({"update_id": 2, "message": {"chat": {"id": -7, "type": "group"}, "text": "트럼프 소식 그만"}})
        lis.handle({"update_id": 3, "message": {"chat": {"id": -7, "type": "group"},
                                                "text": "@sokbo_bot 이스라엘 소식 그만"}})
        self.assertEqual(MuteList(p).get("tg:5"), ["트럼프"])
        # 그룹에서 봇을 안 불러도 분명한 요청은 규칙으로 알아듣는다 (AI는 부를 때만)
        self.assertEqual(MuteList(p).get("tg:-7"), ["트럼프", "이스라엘"])
        lis.handle({"update_id": 4, "callback_query": {"id": "q", "data": "unmute:0",
                                                       "message": {"chat": {"id": -7}, "message_id": 9}}})
        self.assertEqual(MuteList(p).get("tg:-7"), ["이스라엘"])
        self.assertIn("다시 보내", api.edited[-1][2])


class KakaoMuteTest(unittest.TestCase):
    def test_responder_and_sender(self):
        p = prefs()
        r = KakaoResponder(prefs=p)
        out = r.reply("MESSAGE_CREATE", {"botGroupKey": "room1", "content": "제외 손흥민"})
        self.assertIn("보내지 않을게요", out["template"]["outputs"][0]["simpleText"]["text"])
        r.reply("MESSAGE_CREATE", {"botGroupKey": "room1", "content": "@속보봇 이스라엘 소식 그만"})
        self.assertEqual(MuteList(p).get("room1"), ["손흥민", "이스라엘"])
        r.reply("MESSAGE_CREATE", {"botGroupKey": "room1", "content": "제외해제 손흥민"})
        self.assertEqual(MuteList(p).get("room1"), ["이스라엘"])

        class Api:
            sent = []

            def send_message(self, key, body):
                self.sent.append(key)
        api = Api()
        s = KakaoBotSender(token="t", group_keys="room1,room2", api=api, prefs=p)
        s.send(msg("이스라엘, 가자 공습 재개"))
        self.assertEqual(api.sent, ["room2"])


if __name__ == "__main__":
    unittest.main()
