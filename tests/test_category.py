"""분야 분류·받을 분야 설정 테스트 (네트워크 없음)."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sokbo.category import Categorizer, RoomPrefs, keyword_guess, parse_list, wanted  # noqa: E402
from sokbo.kakao_bot import KakaoBotSender, Responder, card  # noqa: E402
from sokbo.pipeline import Message  # noqa: E402

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 8, 15, 0, tzinfo=KST)


def msg(category="", label="[속보]"):
    return Message("breaking", label, "○○ 발표", "연합뉴스", 0, NOW, "https://ex.kr/1", category=category)


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def chat(self, system, user, max_tokens=20):
        self.calls += 1
        return self.answer


class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, key, skill):
        self.sent.append(key)


class CategorizeTest(unittest.TestCase):
    def test_llm_answer(self):
        self.assertEqual(Categorizer(FakeLLM('{"category": "경제"}'))("무엇이든"), "경제")

    def test_llm_alias_and_failure_fallback(self):
        self.assertEqual(Categorizer(FakeLLM('{"category": "IT/과학"}'))("x"), "IT·과학")
        self.assertEqual(Categorizer(FakeLLM(None))("北 탄도미사일 발사"), "북한")
        self.assertEqual(Categorizer(FakeLLM("모름"))("코스피 2% 급락"), "경제")

    def test_keywords(self):
        self.assertEqual(keyword_guess("국회 본회의 탄핵소추안 가결"), "정치")
        self.assertEqual(keyword_guess("서울 아파트 화재…2명 사망자 발생"), "재난·사고")
        self.assertEqual(keyword_guess("무슨 일"), "기타")

    def test_parse_list(self):
        self.assertEqual(parse_list("정치, 경제 it 모름 정치"), ["정치", "경제", "IT·과학"])


class WantedTest(unittest.TestCase):
    def test_rules(self):
        self.assertTrue(wanted(msg("스포츠"), []))                 # 빈 목록 = 전체
        self.assertFalse(wanted(msg("스포츠"), ["정치"]))
        self.assertTrue(wanted(msg("정치"), ["정치"]))
        self.assertTrue(wanted(msg("스포츠", "[긴급]"), ["정치"]))  # 긴급은 항상
        self.assertTrue(wanted(msg(""), ["정치"]))                 # 분류 못 하면 항상

    def test_card_shows_category(self):
        self.assertTrue(card(msg("정치"))["textCard"]["description"].startswith("정치 · 연합뉴스"))


class RoomTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)
        self.path = Path(tempfile.mkdtemp()) / "room_prefs.json"
        self.prefs = RoomPrefs(self.path)
        self.r = Responder(prefs=self.prefs)

    def say(self, content, room="g1"):
        return self.r.reply("MESSAGE_CREATE", {"content": content, "botGroupKey": room})

    def test_welcome_has_picker(self):
        out = self.r.reply("ENTRANCE", {"botGroupKey": "g1"})["template"]
        self.assertEqual(len(out["quickReplies"]), 10)
        self.assertEqual(out["quickReplies"][1]["messageText"], "분야 정치")

    def test_toggle_and_set(self):
        self.say("@속보봇 분야 정치")
        self.assertEqual(self.prefs.get("g1"), ["정치"])
        self.say("분야 경제")
        self.assertEqual(self.prefs.get("g1"), ["정치", "경제"])
        self.say("분야 정치")
        self.assertEqual(self.prefs.get("g1"), ["경제"])
        r = self.say("분야 사회 국제")
        self.assertEqual(self.prefs.get("g1"), ["사회", "국제"])
        self.assertIn("사회, 국제", r["template"]["outputs"][0]["simpleText"]["text"])
        self.say("분야 전체")
        self.assertEqual(self.prefs.get("g1"), [])
        self.assertIsNone(self.prefs.get("g2"))
        self.assertEqual(RoomPrefs(self.path).get("g1"), [])  # 파일에 저장됨

    def test_unknown_category(self):
        r = self.say("분야 날씨")
        self.assertIn("모르는 분야", r["template"]["outputs"][0]["simpleText"]["text"])
        self.assertIsNone(self.prefs.get("g1"))

    def test_sender_filters_per_room(self):
        self.prefs.set("g1", ["정치"])
        api = FakeAPI()
        s = KakaoBotSender(token="t", group_keys="g1,g2", api=api, prefs=self.prefs)
        s.send(msg("스포츠"))
        self.assertEqual(api.sent, ["g2"])   # g1은 정치만, g2는 기본(전체)
        s.send(msg("정치"))
        self.assertEqual(api.sent, ["g2", "g1", "g2"])

    def test_env_default(self):
        os.environ["SOKBO_CATEGORIES"] = "경제"
        try:
            api = FakeAPI()
            KakaoBotSender(token="t", group_keys="g1", api=api, prefs=self.prefs).send(msg("정치"))
            self.assertEqual(api.sent, [])
        finally:
            del os.environ["SOKBO_CATEGORIES"]


class PipelineCategoryTest(unittest.TestCase):
    def test_new_event_categorized_once_and_followup_inherits(self):
        import sqlite3
        from sokbo.events import EventStore
        from sokbo.models import Article
        from sokbo.pipeline import Pipeline
        llm = FakeLLM('{"category": "사회"}')
        p = Pipeline(EventStore(sqlite3.connect(":memory:")), categorize=Categorizer(llm))
        a = Article(title="[속보] 서울중앙지법 부장판사회의 개의", source="연합뉴스", link="https://a/1",
                    published=NOW, priority=1)
        b = Article(title="[속보] 서울중앙지법 부장판사회의 개의", source="뉴시스", link="https://b/1",
                    published=NOW, priority=1)
        out = p.process([a, b], now=NOW)
        self.assertEqual([m.category for m in out], ["사회"])
        self.assertEqual(llm.calls, 1)
        c = Article(title="[2보] 서울중앙지법 부장판사회의 개의…탄핵 대응 논의 시작", source="연합뉴스",
                    link="https://a/2", published=NOW, priority=1)
        out = p.process([c], now=NOW)
        self.assertEqual([(m.kind, m.category) for m in out], [("followup", "사회")])


if __name__ == "__main__":
    unittest.main()
