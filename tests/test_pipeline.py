"""속보 판별 테스트. 제목은 2026-12-07 실제 RSS(연합뉴스·뉴시스)에서 본 형태를 바탕으로 했다."""

import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sokbo.classify import CONDITIONAL, CORRECTION, EXCLUDE, FOLLOWUP, NONE, SEND, classify  # noqa: E402
from sokbo.events import EventStore  # noqa: E402
from sokbo.models import Article  # noqa: E402
from sokbo.pipeline import Pipeline  # noqa: E402

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 7, 17, 0, tzinfo=KST)


def art(title, source="연합뉴스", minutes_ago=5, link=None, priority=1):
    return Article(title=title, source=source, link=link or f"https://ex.kr/{abs(hash((title, source)))}",
                   published=NOW - timedelta(minutes=minutes_ago), priority=priority)


class ClassifyTest(unittest.TestCase):
    def check(self, title, category, core=None):
        c = classify(title)
        self.assertEqual(c.category, category, title)
        if core is not None:
            self.assertEqual(c.core, core)

    def test_send_tags(self):
        self.check("[속보] 서울중앙지법 부장판사회의, 정족수 미달로 개의 대기", SEND,
                   "서울중앙지법 부장판사회의, 정족수 미달로 개의 대기")
        self.check("[속보]울산 이동경, 2년 연속 K리그1 MVP", SEND, "울산 이동경, 2년 연속 K리그1 MVP")
        self.check("【 긴급 】 ○○ 발생", SEND)
        self.check("<1보> ○○ 발표", SEND)
        self.check("○○ 발표 [2보]", SEND)  # 제목 중간·끝에 있어도 인정

    def test_followup_only(self):
        self.check("새만금방조제 공사현장서 70대 작업자 바다에 빠져 숨져(종합)", FOLLOWUP)
        self.check("[종합2보] ○○", FOLLOWUP)
        self.check("[상보] ○○", FOLLOWUP)

    def test_conditional_and_priority(self):
        self.check("[단독] ○○", CONDITIONAL)
        self.check("[특징주] 고려아연, 게르마늄 가격상승에 12%↑(종합)", CONDITIONAL)
        self.check("[단독][속보] ○○", SEND)
        self.check("[1보 정정] ○○", CORRECTION)
        self.check("[바로잡습니다] ○○", CORRECTION)

    def test_exclude_and_none(self):
        self.check("[쇼츠] 감귤 터지고 창고 지붕 '송송'", EXCLUDE)
        self.check("[영상] 주먹만 한 우박에 '와장창'", EXCLUDE)
        self.check("[ 포토 ] ○○", EXCLUDE)
        self.check("[표] 코스피 지수선물·옵션 시세표(7일)-3", NONE)
        self.check("[양산소식]겨울철 화재 예방", NONE)

    def test_non_tag_parens_kept(self):
        c = classify("[속보] 코스피 0.3% 내린 5,200대 마감(7일)")
        self.assertEqual(c.core, "코스피 0.3% 내린 5,200대 마감(7일)")  # 숫자·괄호 그대로


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.p = Pipeline(EventStore(sqlite3.connect(":memory:")))

    def test_breaking_format(self):
        msgs = self.p.process([art("[속보] 서울중앙지법 부장판사회의 개의 대기", link="https://www.yna.co.kr/view/A1")], NOW)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].render(),
                         "[속보] 서울중앙지법 부장판사회의 개의 대기\n- 출처: 연합뉴스\n"
                         "- 시각: 2026-12-07 16:55\n- 링크: https://www.yna.co.kr/view/A1")

    def test_group_same_event_earliest_first(self):
        msgs = self.p.process([
            art("[속보] 서울중앙지법 부장판사회의, 정족수 미달로 개의 대기", "뉴시스", minutes_ago=3),
            art("[속보] 서울중앙지법 부장판사회의 정족수 미달…개의 대기", "연합뉴스", minutes_ago=6),
            art("[속보] 중앙지법 부장판사회의, 정족수 미달로 개의 못해", "뉴스1", minutes_ago=4),
        ], NOW)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].source, "연합뉴스")  # 가장 먼저 나온 기사가 대표
        self.assertIn("- 출처: 연합뉴스 외 2곳", msgs[0].render())

    def test_different_events_not_grouped(self):
        msgs = self.p.process([
            art("[속보] 서울중앙지법 부장판사회의 개의 대기"),
            art("[속보] 울산 이동경, 2년 연속 K리그1 MVP", "뉴시스"),
        ], NOW)
        self.assertEqual(len(msgs), 2)

    def test_old_article_dropped(self):
        self.assertEqual(self.p.process([art("[속보] ○○ 발표", minutes_ago=200)], NOW), [])

    def test_conditional(self):
        self.assertEqual(self.p.process([art("[단독] 검찰, ○○ 압수수색")], NOW), [])  # 기본은 끔
        self.assertEqual(self.p.process([art("[특징주] 고려아연 12%↑")], NOW), [])
        p = Pipeline(EventStore(sqlite3.connect(":memory:")), {"conditional_send": ["특징주"]})
        self.assertEqual(p.process([art("[특징주] 고려아연 12%↑")], NOW)[0].label, "[특징주]")

    def test_standalone_jonghap_not_sent(self):
        self.assertEqual(self.p.process([art("새만금방조제 공사현장서 70대 작업자 숨져(종합)")], NOW), [])

    def test_followup_and_correction(self):
        self.p.process([art("[속보] 경기 ○○공장 화재…3명 사망", minutes_ago=30)], NOW)
        later = NOW + timedelta(minutes=20)
        # 같은 내용의 다른 언론사 기사 → 보내지 않음
        self.assertEqual(self.p.process([art("[속보] 경기 ○○공장 화재로 3명 사망", "뉴시스", minutes_ago=0)], later), [])
        # 새 내용이 있는 2보 → [후속]
        msgs = self.p.process([art("[2보] 경기 ○○공장 화재 사망 3명·부상 12명…대응 2단계 발령", minutes_ago=0)], later)
        self.assertEqual([m.label for m in msgs], ["[후속]"])
        # 정정 → [정정] + 바뀐 내용
        msgs = self.p.process([art("[1보 정정] 경기 ○○공장 화재…2명 사망", minutes_ago=0)], later)
        self.assertEqual(msgs[0].label, "[정정]")
        self.assertIn("(기존) 경기 ○○공장 화재…3명 사망 → (정정) 경기 ○○공장 화재…2명 사망", msgs[0].render())

    def test_correction_of_unsent_is_ignored(self):
        self.assertEqual(self.p.process([art("[정정] 전혀 다른 기사 제목")], NOW), [])

    def test_events_prune(self):
        self.p.process([art("[속보] ○○ 발표")], NOW)
        self.p.events.prune(NOW + timedelta(days=8))
        self.assertEqual(self.p.events.recent(NOW + timedelta(days=8)), [])

    def test_portal_never_source(self):
        msgs = self.p.process([art("[속보] ○○ 발표", "뉴스1")], NOW)
        self.assertNotIn("네이버", msgs[0].render())


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def same_event(self, a, b):
        self.calls += 1
        return self.answer

    def has_new_info(self, core, sent):
        self.calls += 1
        return self.answer

    def already_sent(self, core, sent):
        self.calls += 1
        return None if self.answer is None else int(self.answer)


class LLMAssistTest(unittest.TestCase):
    A = "서울중앙지법 부장판사회의, 정족수 미달로 개의 대기"
    B = "중앙지법 판사들 탄핵 대응 회의 돌입"  # 규칙 점수는 애매한 구간

    def run_pair(self, llm):
        p = Pipeline(EventStore(sqlite3.connect(":memory:"), llm=llm))
        p.process([art("[속보] " + self.A, minutes_ago=10)], NOW)
        return p.process([art("[속보] " + self.B, "뉴시스", minutes_ago=0)], NOW + timedelta(minutes=5))

    def test_llm_says_same(self):
        llm = FakeLLM(True)
        self.assertEqual(self.run_pair(llm), [])  # 같은 사건으로 묶여 안 나감
        self.assertEqual(llm.calls, 1)

    def test_llm_says_different(self):
        self.assertEqual(len(self.run_pair(FakeLLM(False))), 1)

    def test_llm_failure_falls_back(self):
        self.assertEqual(len(self.run_pair(FakeLLM(None))), 1)  # 실패하면 규칙대로

    def test_llm_not_called_for_clear_cases(self):
        llm = FakeLLM(False)
        p = Pipeline(EventStore(sqlite3.connect(":memory:"), llm=llm))
        p.process([art("[속보] 경기 공장 화재…3명 사망")], NOW)
        p.process([art("[속보] 경기 공장 화재로 3명 사망", "뉴시스")], NOW)
        self.assertEqual(llm.calls, 0)  # 첫 속보이거나 글자만으로 같은 사건이면 묻지 않음
        p.process([art("전혀 다른 일반 기사(종합)", "뉴시스")], NOW)
        self.assertEqual(llm.calls, 0)  # 보낸 적 없는 사건의 (종합)도 묻지 않음

    def test_reworded_breaking_not_sent(self):
        """2026-12-19 정상회담 '2시간 진행'이 표현만 바뀌어 여러 번 나간 문제."""
        class Picks(FakeLLM):
            def already_sent(self, core, sent):
                self.seen = sent
                return 2
        llm = Picks(None)
        p = Pipeline(EventStore(sqlite3.connect(":memory:"), llm=FakeLLM(False)))
        p.process([art("[속보] 울산 이동경, 2년 연속 K리그1 MVP")], NOW)
        p.process([art('[속보] 위성락 "거의 2시간에 걸쳐 일정 가졌다"')], NOW)
        p.events.llm = llm
        self.assertEqual(p.process([art("[속보] 한미 마러라고 정상회담 110분여간 진행", "SBS")], NOW), [])
        self.assertEqual(len(llm.seen), 2)  # 글자가 겹치지 않는 사건까지 모두 보여 준다
        ev = next(e for e in p.events.recent(NOW) if "위성락" in e.first_title)
        self.assertIn("SBS", ev.sources)

    def test_index_close_sent_separately(self):
        """LLM이 코스닥 마감을 코스피 소식과 같다고 봐도 따로 보낸다."""
        p = Pipeline(EventStore(sqlite3.connect(":memory:"), llm=FakeLLM(True)))  # 늘 첫 번째와 같다고 답함
        send = lambda t, s="연합뉴스": len(p.process([art("[속보] " + t, s)], NOW))
        self.assertEqual(send("코스피, 혼조세 끝에 약보합…코스닥은 강세"), 1)
        self.assertEqual(send("코스피, 3.21포인트(0.06%) 내린 5150.48에 마감"), 1)
        self.assertEqual(send("코스닥, 3.46포인트(0.47%) 오른 746.92에 마감"), 1)
        self.assertEqual(send("코스피 0.06%↓ 5150.48 마감", "뉴시스"), 0)  # 같은 지수의 마감은 한 번만
        self.assertEqual(send("코스닥 0.47%↑ 746.92 마감", "뉴시스"), 0)
        self.assertEqual(send("코스피 0.06% 내린 5150.48 마감…코스닥은 0.47% 오른 746.92", "이데일리"), 0)  # 둘 다 이미 보냄
        self.assertEqual(send("코스닥 장중 강세", "뉴시스"), 0)            # 마감이 아니면 LLM 판단대로

    def test_client_already_sent(self):
        from sokbo.llm import LLMClient
        c = LLMClient("https://x/v1", "k", "m")
        for content, want in (('{"same": 2}', 2), ('{"same": 0}', 0), ('{"same": 9}', None),
                              ('{"same": true}', None), ('{"same": "2"}', None), ("", None), ("{}", None)):
            c._post = lambda body, t=content: {"choices": [{"message": {"content": t}}]}
            self.assertEqual(c.already_sent("새", ["가", "나"]), want, content)

    def test_client_parses_and_limits(self):
        from sokbo.llm import LLMClient
        c = LLMClient("https://x/v1", "k", "m", daily_limit=1)
        c._post = lambda body: {"choices": [{"message": {"content": '답: {"same": true}'}}]}
        self.assertTrue(c.same_event("a", "b"))
        self.assertIsNone(c.same_event("a", "b"))  # 하루 한도 초과 → None

    def test_client_from_env_off_without_keys(self):
        import os
        from sokbo.llm import LLMClient
        for k in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
            os.environ.pop(k, None)
        self.assertIsNone(LLMClient.from_env())


class FollowupNewInfoTest(unittest.TestCase):
    """2026-12-19 대전 숙박시설 화재에서 새 내용 없는 [후속]이 거듭 나간 문제."""
    FIRST = '[속보] 소방 "대전 숙박시설 화재로 1명 심정지"'
    MORE = '6층 규모 대전 숙박시설 불…소방 "1명 심정지·5명 중상"(종합)'
    AGE = "대전 6층 숙박시설서 불…30대 여성 심정지·5명 중상(종합)"
    SMOKE = "대전 숙박시설서 화재…1명 심정지 등 6명 중상, 25명 연기흡입(종합)"
    REPEAT = '대전 6층 숙박시설 불…소방 "1명 심정지·5명 중상"(종합)'

    def feed(self, llm, *titles):
        p = Pipeline(EventStore(sqlite3.connect(":memory:"), llm=llm))
        sent = []
        for i, t in enumerate(titles):
            now = NOW + timedelta(minutes=i)
            sent += [(m.label, m.core) for m in p.process([art(t, f"언론사{i}", minutes_ago=0)], now)]
        return sent

    def test_repeat_not_sent_without_llm(self):
        sent = self.feed(None, self.FIRST, self.MORE, self.AGE, self.SMOKE, self.REPEAT)
        self.assertEqual([label for label, _ in sent], ["[속보]", "[후속]", "[후속]", "[후속]"])
        self.assertNotIn("대전 6층 숙박시설 불", sent[-1][1])

    def test_llm_failure_uses_rules(self):
        sent = self.feed(FakeLLM(None), self.FIRST, self.MORE, self.AGE, self.REPEAT)
        self.assertEqual(len(sent), 3)

    def test_llm_decides_new_info(self):
        self.assertEqual(len(self.feed(FakeLLM(False), self.FIRST, self.MORE)), 1)
        self.assertEqual(len(self.feed(FakeLLM(True), self.FIRST, self.MORE, self.AGE)), 3)

    def test_changed_number_is_new(self):
        a = "[속보] 경기 화성시 배터리 공장 대형 화재로 작업자 3명 사망 소방당국 대응 2단계 발령"
        b = "경기 화성시 배터리 공장 대형 화재로 작업자 4명 사망 소방당국 대응 2단계 발령(종합)"
        self.assertEqual(len(self.feed(None, a, b)), 2)  # 글자는 거의 같아도 사망자 수가 바뀜
        self.assertEqual(len(self.feed(None, a, b.replace("4명", "3명"))), 1)

    def test_client_new_info(self):
        from sokbo.llm import LLMClient
        c = LLMClient("https://x/v1", "k", "m")
        bodies = []
        c._post = lambda body: bodies.append(body) or {"choices": [{"message": {"content": '{"new": false}'}}]}
        self.assertIs(c.has_new_info("새 제목", ["보낸 1", "보낸 2"]), False)
        self.assertIn("- 보낸 1\n- 보낸 2", bodies[0]["messages"][1]["content"])
        c._post = lambda body: {"choices": [{"message": {"content": ""}}]}
        self.assertIsNone(c.has_new_info("새 제목", ["보낸 1"]))


class SenderTest(unittest.TestCase):
    def test_telegram_payload(self):
        from sokbo.senders import TelegramSender
        from sokbo.pipeline import Message
        t = TelegramSender(token="x", chat_id="123")
        msg = Message("breaking", "[속보]", "○○ 발표", "연합뉴스", 1, NOW, "https://ex.kr/1")
        p = t.payload(msg)
        self.assertEqual(p["chat_id"], "123")
        self.assertTrue(p["text"].startswith("[속보] ○○ 발표\n- 출처: 연합뉴스 외 1곳"))

    def test_outbox_rotation(self):
        import tempfile
        from sokbo.senders import FileSender
        from sokbo.pipeline import Message
        d = Path(tempfile.mkdtemp())
        f = FileSender(d / "outbox.log", max_bytes=300)
        msg = Message("breaking", "[속보]", "○○ 발표", "연합뉴스", 0, NOW, "https://ex.kr/1")
        for _ in range(10):
            f.send(msg)
        self.assertTrue((d / "outbox.log.1").exists())
        self.assertLess((d / "outbox.log").stat().st_size, 600)
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["outbox.log", "outbox.log.1"])

    def test_telegram_skipped_without_keys(self):
        import os
        from sokbo.senders import build_senders
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        self.assertEqual(build_senders(["telegram"], Path(".")), [])


if __name__ == "__main__":
    unittest.main()
