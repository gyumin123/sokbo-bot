"""도움말·/why·오판 신고·관심 키워드·방해 금지·요약 테스트 (네트워크 없이)."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sokbo import delivery as dl  # noqa: E402
from sokbo.category import RoomPrefs  # noqa: E402
from sokbo.events import EventStore  # noqa: E402
from sokbo.journal import Journal  # noqa: E402
from sokbo.llm import LLMClient  # noqa: E402
from sokbo.models import Article  # noqa: E402
from sokbo.mute import rule_intent  # noqa: E402
from sokbo.pipeline import Pipeline  # noqa: E402
from sokbo.store import Store  # noqa: E402
from sokbo.telegram_bot import COMMANDS, HELP_TEXT, Responder, TelegramSender, UpdateListener  # noqa: E402
from tests.test_telegram import FakeAPI, msg  # noqa: E402

KST = timezone(timedelta(hours=9))


class EditAPI(FakeAPI):
    def __init__(self):
        super().__init__()
        self.markups = []

    def edit_markup(self, chat_id, message_id, reply_markup):
        self.markups.append((chat_id, message_id, reply_markup))


def setup_bot(chat="111"):
    d = tempfile.mkdtemp()
    db = str(Path(d) / "sokbo.db")
    store = Store(db)
    journal = Journal(db)
    prefs = RoomPrefs(Path(d) / "room_prefs.json")
    pipeline = Pipeline(EventStore(store.db), journal=journal)
    api = FakeAPI()
    sender = TelegramSender(token="t", chat_id=chat, api=api, prefs=prefs, journal=journal,
                            delivery=dl.Delivery(db))
    responder = Responder(prefs=prefs, chat_ids=lambda: sender.chat_ids, journal=journal)
    return store, journal, prefs, pipeline, api, sender, responder


def art(title, minutes_ago=5, source="연합뉴스", link=None):
    now = datetime.now().astimezone()
    return Article(title=title, source=source, link=link or f"https://x.kr/{abs(hash(title))}",
                   published=now - timedelta(minutes=minutes_ago), priority=1)


def feed(store, pipeline, sender, *articles):
    new = store.add_new(list(articles))
    for m in pipeline.process(new):
        sender.send(m)


class HelpTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)

    def test_spoken_help(self):
        r = Responder()
        for said in ("너는 어떤걸 할수있어", "너는 뭘 할 수 있어?", "기능 알려줘", "할 수 있는 거 뭐야", "도움말"):
            got = r.on_text(1, said, free_text=True)
            self.assertEqual(got[0], HELP_TEXT, said)
        self.assertIsNone(r.on_text(1, "너는 뭘 할 수 있어?"))  # 그룹 잡담(봇을 안 부름)에는 답하지 않음
        self.assertEqual(r.on_text(1, "/help@haeni_sokbo_bot")[0], HELP_TEXT)

    def test_help_lists_every_command(self):
        for c in COMMANDS:
            if c["command"] != "help":
                self.assertIn("/" + c["command"], HELP_TEXT)
        for c in ("start", "category", "exclude", "include", "recent", "why", "feedback", "watch", "quiet", "summary"):
            self.assertIn(c, [x["command"] for x in COMMANDS])

    def test_mute_sentence_still_mutes(self):
        r = Responder(prefs=RoomPrefs(Path(tempfile.mkdtemp()) / "p.json"))
        self.assertIn("보내지 않을게요", r.on_text(1, "손흥민 소식은 이제 그만", free_text=True)[0])


class RouteTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)
        self.store, self.journal, self.prefs, self.pipe, self.api, self.sender, self.r = setup_bot()

    def test_recent_survives_restart_and_spoken(self):
        feed(self.store, self.pipe, self.sender, art("[속보] 첫 소식 발표"), art("[속보] 둘째 사건 발생"))
        fresh = Responder(prefs=self.prefs, journal=self.journal)  # 봇이 다시 켜진 상태 (메모리 비어 있음)
        for said in ("최근기사보여줘", "방금 온 속보 다시 보여줘"):
            text, _ = fresh.on_text(111, said, free_text=True)
            self.assertIn("[속보] 둘째 사건 발생", text, said)
        self.assertIn("[속보] 첫 소식 발표", fresh.on_text(111, "/recent")[0])
        self.assertIn("아직 이 채팅으로", fresh.on_text(222, "/recent")[0])  # 채팅마다 따로

    def test_recent_falls_back_to_outbox(self):
        from sokbo.senders import FileSender
        path = Path(tempfile.mkdtemp()) / "outbox.log"
        for core in ("옛 소식 하나", "옛 소식 둘"):
            FileSender(path).send(msg(core))
        text, _ = Responder(journal=self.journal, outbox=path).on_text(111, "/recent")
        self.assertTrue(text.startswith("[속보] 옛 소식 둘"))
        self.assertIn("업데이트 전 발송 기록", text)

    def test_digest_falls_back_to_outbox(self):
        from sokbo.senders import FileSender
        path = Path(tempfile.mkdtemp()) / "outbox.log"
        FileSender(path).send(msg("국회 예산안 통과", published=datetime.now().astimezone()))
        FileSender(path).send(msg("국회 예산안 통과…총 700조원", kind="followup", label="[후속]"))
        FileSender(path).send(msg("서울 대설특보 발령"))
        text, _ = Responder(journal=self.journal, outbox=path).on_text(111, "/summary 지금")
        self.assertIn("지금까지 속보 요약", text)
        self.assertIn("소식 2개 · 속보 3건", text)
        self.assertIn("국회 예산안 통과</a> (연합뉴스", text)
        self.assertIn("외 1건", text)
        self.assertIn('<a href="https://www.yna.co.kr/view/AKR1">', text)
        self.assertIn("업데이트 전 발송분", text)
        feed(self.store, self.pipe, self.sender, art("[속보] 업데이트 뒤 소식"))  # 기록이 생긴 뒤 발송분은 기록에서
        text, _ = Responder(journal=self.journal, outbox=path).on_text(111, "/summary 지금")
        self.assertIn("업데이트 뒤 소식", text)

    def test_group_mention(self):
        feed(self.store, self.pipe, self.sender, art("[속보] 첫 소식 발표"))
        api = FakeAPI()
        lis = UpdateListener(api, Responder(prefs=self.prefs, journal=self.journal, chat_ids=lambda: ["111"]))
        lis.username = "haeni_sokbo_bot"
        lis.handle({"update_id": 1, "message": {"chat": {"id": 111, "type": "group"}, "text": "최근기사보여줘"}})
        self.assertIn("첫 소식", api.sent[0][1])  # 받기만 하면 '최근'으로 시작하는 말은 그룹에서도 답한다
        lis.handle({"update_id": 2, "message": {"chat": {"id": 111, "type": "group"},
                                                "text": "@haeni_sokbo_bot 아까 온 소식 뭐였지"}})
        self.assertIn("첫 소식", api.sent[1][1])

    def test_rules_for_settings(self):
        r = self.r
        self.assertIn("23시~7시", r.on_text(111, "방해금지 23시부터 7시까지 해줘", free_text=True)[0])
        self.assertIn("껐어요", r.on_text(111, "방해 금지 꺼줘", free_text=True)[0])
        r.on_text(111, "요약은 7시랑 21시에 보내줘", free_text=True)
        self.assertEqual(self.prefs.get("digest:tg:111"), [7, 21])
        self.assertIn("꺼져 있어요", r.on_text(111, "요약 필요 없어", free_text=True)[0])

    def test_group_free_speech(self):
        class LLM:
            calls = 0

            def chat(self, system, user, max_tokens=20):
                LLM.calls += 1
                return '{"action": "recent", "arg": ""}'
        feed(self.store, self.pipe, self.sender, art("[속보] 첫 소식 발표"))
        api = FakeAPI()
        lis = UpdateListener(api, Responder(prefs=self.prefs, journal=self.journal, llm=LLM(),
                                            chat_ids=lambda: ["111"]))
        lis.username, lis.bot_id = "haeni_sokbo_bot", 999
        g = {"id": 111, "type": "supergroup"}
        lis.handle({"update_id": 1, "message": {"message_id": 1, "chat": g, "text": "너가 할 수 있는거 보여줘"}})
        self.assertIn("할 수 있는 일", api.sent[-1][1])
        lis.handle({"update_id": 2, "message": {"message_id": 2, "chat": g, "text": "손흥민 소식 그만줘"}})
        self.assertIn("보내지 않을게요", api.sent[-1][1])
        lis.handle({"update_id": 3, "message": {"message_id": 3, "chat": g, "text": "오늘 점심 뭐 먹지"}})
        self.assertEqual(len(api.sent), 2)
        self.assertEqual(LLM.calls, 0)  # 봇을 안 부른 그룹 대화는 AI에게 보내지 않는다
        lis.handle({"update_id": 4, "message": {"message_id": 4, "chat": g, "text": "속보봇아 아까 뭐 왔었어"}})
        self.assertEqual(LLM.calls, 1)
        self.assertIn("첫 소식", api.sent[-1][1])
        lis.handle({"update_id": 5, "message": {"message_id": 5, "chat": g, "text": "/exclude 한미정상회담"}})
        self.assertIn("앞으로 '한미정상회담'", api.sent[-1][1])

    def test_llm_route(self):
        class LLM:
            def __init__(self, out):
                self.out, self.calls = out, 0

            def chat(self, system, user, max_tokens=20):
                self.calls += 1
                return self.out
        r = Responder(prefs=self.prefs, journal=self.journal, llm=LLM('{"action": "watch", "arg": "삼성전자"}'))
        self.assertIn("꼭 보낼게요", r.on_text(111, "삼전 관련은 놓치고 싶지 않아", free_text=True)[0])
        r = Responder(prefs=self.prefs, journal=self.journal, llm=LLM('{"action": "category", "arg": "경제"}'))
        self.assertIn("지금 받는 분야: 경제", r.on_text(111, "경제 뉴스만 받고 싶어", free_text=True)[0])
        llm = LLM('{"action": "none"}')
        r = Responder(prefs=self.prefs, journal=self.journal, llm=llm)
        self.assertIsNone(r.on_text(111, "오늘 날씨 좋다", free_text=True))
        r.on_text(111, "최근 속보 보여줘", free_text=True)
        self.assertEqual(llm.calls, 1)  # 분명한 말은 AI에게 묻지 않는다
        r = Responder(prefs=self.prefs, journal=self.journal, llm=LLM(None))  # AI 실패 → 규칙
        self.assertIn("보내지 않을게요", r.on_text(111, "손흥민 소식 그만", free_text=True)[0])


class WhyTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)
        self.store, self.journal, self.prefs, self.pipe, self.api, self.sender, self.r = setup_bot()

    def test_reasons(self):
        feed(self.store, self.pipe, self.sender,
             art("[속보] 손흥민, 토트넘 복귀 확정"),
             art("[포토] 손흥민 입국"),
             art("손흥민 인터뷰 기사"),
             art("[속보] 손흥민 옛 기사", minutes_ago=600))
        feed(self.store, self.pipe, self.sender, art("[속보] 손흥민 토트넘 복귀 확정", source="뉴시스"))
        text, kb = self.r.on_text(111, "/why 손흥민")
        self.assertIn("이 채팅으로 보냈어요", text)
        self.assertIn("이미 보낸 소식과 같다고 봤어요", text)
        self.assertIn("보내지 않는 말머리", text)
        self.assertIn("속보 말머리가 없어요", text)
        self.assertIn("오래된 기사", text)
        self.assertIn("fb:miss:", json.dumps(kb))  # 같은 소식으로 거른 것은 놓침 신고 버튼

    def test_category_and_mute_per_chat(self):
        self.r.on_text(111, "/category 경제")
        self.r.on_text(111, "/exclude 이스라엘")
        p = Pipeline(EventStore(self.store.db), categorize=lambda t: "국제", journal=self.journal)
        feed(self.store, p, self.sender, art("[속보] 이스라엘, 가자지구 공습"))
        text, _ = self.r.on_text(111, "/why 이스라엘")
        self.assertIn("꺼 둔 분야", text)
        self.r.on_text(111, "/category 전체")
        feed(self.store, p, self.sender, art("[속보] 이스라엘 총리 사임 발표"))
        text, _ = self.r.on_text(111, "이스라엘 속보 왜 안 왔어?", free_text=True)
        self.assertIn("받지 않기로 한 키워드", text)

    def test_not_collected_and_startup(self):
        text, _ = self.r.on_text(111, "/why 없는말")
        self.assertIn("들어간 기사가 없어요", text)
        self.store.add_new([art("[속보] 시작 때 있던 기사")])  # 시작할 때는 기록만 한다
        text, _ = self.r.on_text(111, "왜 시작 때 있던 소식 안 와?", free_text=True)
        self.assertIn("처음 켰을 때", text)
        self.assertIn("키워드를 붙여", self.r.on_text(111, "/why")[0])


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)
        self.store, self.journal, self.prefs, self.pipe, self.api, self.sender, self.r = setup_bot()

    def test_button_on_message_and_duplicate_report(self):
        feed(self.store, self.pipe, self.sender, art("[속보] 뉴욕증시 하락 마감"))
        feed(self.store, self.pipe, self.sender, art("[속보] '투표록 변조' 혐의 선관위 직원 구속…2명은 기각"))
        feed(self.store, self.pipe, self.sender, art("[속보] '투표록 조작' 선관위 직원 구속…특검 수사는 중앙선관위 윗선으로"))
        chat, text, kb = self.api.sent[-1]
        data = kb["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(data.startswith("fb:dup:"))
        api = EditAPI()
        lis = UpdateListener(api, self.r)
        lis.handle({"update_id": 1, "callback_query": {"id": "q", "data": data, "from": {"id": 5, "first_name": "규민"},
                                                       "message": {"message_id": 9, "chat": {"id": 111}, "text": text}}})
        self.assertIn("중복으로 신고", api.answered[0][1])
        self.assertIn("신고됨", json.dumps(api.markups[0][2], ensure_ascii=False))
        f = self.journal.recent_feedback()[0]
        self.assertEqual((f["kind"], f["core"], f["compared"]), ("duplicate", "'투표록 조작' 선관위 직원 구속…특검 수사는 중앙선관위 윗선으로", ["'투표록 변조' 혐의 선관위 직원 구속…2명은 기각"]))
        lis.handle({"update_id": 2, "callback_query": {"id": "q2", "data": data, "from": {"id": 5},
                                                       "message": {"message_id": 9, "chat": {"id": 111}, "text": text}}})
        self.assertIn("이미 신고", api.answered[1][1])
        self.assertIn("중복 1건", self.r.on_text(111, "/feedback")[0])
        ex = self.journal.examples("already_sent")
        self.assertIn("같은 소식이었다", ex[0])

    def test_unrelated_news_is_not_paired(self):
        feed(self.store, self.pipe, self.sender, art("[속보] 뉴욕증시 하락 마감"))
        feed(self.store, self.pipe, self.sender, art("[속보] 서강대 학생총회 개의"))
        got = self.r.report_duplicate(111, {"id": 5}, 2, self.api.sent[-1][1])
        self.assertIn("찾지 못해", got)
        self.assertEqual(self.journal.recent_feedback()[0]["compared"], [])
        self.assertEqual(self.journal.examples("already_sent"), [])

    def test_old_wrong_pairs_are_not_examples(self):
        for i, (core, prev) in enumerate((
                ("서울대 학생총회 개의…계엄 후 2년만", "서울대 학생총회 정족수 1631명 충족"),
                ("서강대 학생총회 개의", "뉴욕증시 하락 마감"), ("환율 1332.4원 마감", "코스피 마감"),
                ("코스닥 개장", "美 증시 마감"), ("이 대통령, 신년사 발표", "이 대통령 \"엄정 대응\" 지시"))):
            self.journal.add_feedback(chat_id="111", user_id=str(i), kind="duplicate", reason="breaking", core=core,
                                      compared=[prev])
        ex = self.journal.examples("already_sent")
        self.assertEqual(len(ex), 1, ex)
        self.assertIn("1631명 충족", ex[0])
        self.assertNotIn("비교한 속보: 뉴욕증시", self.r.feedback_view("111")[0])

    def test_late_report_uses_time_of_message(self):
        now = datetime.now().astimezone()
        for hours, event, core in ((10, 1, "국힘, '탄핵소추 취소 결의안' 당론 추진"),
                                   (9, 2, "국민의힘, 탄핵소추 취소 결의안 당론 채택"),
                                   (1, 3, "국민의힘, 탄핵소추 취소 결의안 제출")):
            self.journal.record(core=core, verdict="sent", reason="sent", event_id=event, chat_id="111",
                                now=now - timedelta(hours=hours))
        self.r.report_duplicate(111, {"id": 5}, 2, "⭐ [속보] 국민의힘, 탄핵소추 취소 결의안 당론 채택")
        self.assertEqual(self.journal.recent_feedback()[0]["compared"], ["국힘, '탄핵소추 취소 결의안' 당론 추진"])

    def test_missed_report_becomes_example(self):
        feed(self.store, self.pipe, self.sender, art("[속보] 서울 강남 화재 발생"))
        feed(self.store, self.pipe, self.sender, art("[속보] 서울 강남 화재 발생 진화 중", source="뉴시스"))
        _, kb = self.r.on_text(111, "/why 강남 화재")
        data = kb["inline_keyboard"][0][0]["callback_data"]
        api = EditAPI()
        UpdateListener(api, self.r).handle({"update_id": 1, "callback_query": {
            "id": "q", "data": data, "from": {"id": 5}, "message": {"message_id": 3, "chat": {"id": 111}}}})
        self.assertIn("놓친 속보로 신고", api.answered[0][1])
        self.assertIn("다른 소식이었다", self.journal.examples("already_sent")[0])

    def test_examples_go_into_llm_prompt(self):
        c = LLMClient("https://x/v1", "k", "m")
        seen = []
        c.chat = lambda system, user, max_tokens=20: seen.append(system) or '{"same": 0}'
        c.examples = lambda purpose: ["'A' 는 이미 보낸 'B' 와 같은 소식이었다"] if purpose == "already_sent" else []
        c.already_sent("새 제목", ["보낸 제목"])
        self.assertIn("바로잡은 최근 사례", seen[0])
        c.has_new_info("새 제목", ["보낸 제목"])
        self.assertNotIn("바로잡은", seen[1])


class WatchTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)
        self.store, self.journal, self.prefs, self.pipe, self.api, self.sender, self.r = setup_bot()

    def test_watch_beats_category_and_mute(self):
        self.r.on_text(111, "/category 정치")
        self.r.on_text(111, "/exclude 삼성")
        self.assertIn("꼭 보낼게요", self.r.on_text(111, "/watch 삼성전자")[0])
        p = Pipeline(EventStore(self.store.db), categorize=lambda t: "경제", journal=self.journal)
        feed(self.store, p, self.sender, art("[속보] 삼성전자 실적 발표"), art("[속보] 현대차 신차 공개"))
        self.assertEqual(len(self.api.sent), 1)
        self.assertTrue(self.api.sent[0][1].startswith("⭐ [속보] 삼성전자"))

    def test_many_keywords_at_once(self):
        r, p = self.r, self.prefs
        r.on_text(111, "/watch ai, 삼성전자, 손흥민")
        self.assertEqual(p.get("watch:tg:111"), ["ai", "삼성전자", "손흥민"])
        r.on_text(111, "/unwatch ai, 손흥민")
        self.assertEqual(p.get("watch:tg:111"), ["삼성전자"])
        r.on_text(111, "/exclude 로또, 연금복권, 코인")
        r.on_text(111, "/include 로또, 코인")
        self.assertEqual(p.get("mute:tg:111"), ["연금복권"])
        r.on_text(111, "ai, 엔비디아, 손흥민 관심키워드로", free_text=True)
        self.assertEqual(p.get("watch:tg:111"), ["삼성전자", "ai", "엔비디아", "손흥민"])
        r.on_text(111, "제외 키워드 추가: 이스라엘, 가자", free_text=True)
        self.assertEqual(p.get("mute:tg:111"), ["연금복권", "이스라엘", "가자"])
        r.on_text(111, "이스라엘, 가자 다시 받을래", free_text=True)
        self.assertEqual(p.get("mute:tg:111"), ["연금복권"])

    def test_spoken_watch_and_unwatch(self):
        self.assertEqual(rule_intent("삼성전자 소식은 꼭 알려줘"), ("watch", ["삼성전자"]))
        self.assertEqual(rule_intent("삼성전자 관심 해제"), ("unwatch", ["삼성전자"]))
        self.assertEqual(rule_intent("손흥민 다시 보내줘"), ("remove", ["손흥민"]))
        self.r.on_text(111, "삼성전자 소식은 꼭 알려줘", free_text=True)
        self.assertEqual(self.prefs.get("watch:tg:111"), ["삼성전자"])
        _, kb = self.r.on_text(111, "/watch")
        api = FakeAPI()
        UpdateListener(api, self.r).handle({"update_id": 1, "callback_query": {
            "id": "q", "data": kb["inline_keyboard"][0][0]["callback_data"],
            "message": {"message_id": 1, "chat": {"id": 111}}}})
        self.assertIsNone(self.prefs.get("watch:tg:111"))


class DigestGroupTest(unittest.TestCase):
    def test_same_briefing_grouped_by_rule(self):
        items = [{"core": c} for c in ('靑, 한미 회담 후 "골프 가능성 없다고 봐"', '靑, 한미회담 후"안보 현안 본격 논의"',
                                      '靑 "한미회담서 전작권 논의…성과"', '"1명 사망" 11년 만에 메르스 확진자 발생')]
        self.assertEqual(dl.group_topics(items), [[0, 1, 2], [3]])

    def test_llm_grouping_and_bad_answer(self):
        class LLM:
            def __init__(self, out):
                self.out = out

            def chat(self, system, user, max_tokens=20):
                return self.out
        items = [{"core": c} for c in ("가", "나", "다")]
        self.assertEqual(dl.group_topics(items, LLM('{"groups": [[1, 3], [2]]}')), [[0, 2], [1]])
        self.assertEqual(dl.group_topics(items, LLM('{"groups": [[1]]}')), [[0], [1], [2]])  # 빠진 번호 → 규칙

    def test_html_mode_and_escape(self):
        from sokbo.telegram_bot import HTML, TelegramAPI
        bodies = []
        api = TelegramAPI("t")
        api.call = lambda method, body=None, timeout=10: bodies.append(body)
        api.send_message(1, HTML("<b>x</b>"))
        api.send_message(1, "<b>x</b>")
        self.assertEqual(bodies[0]["parse_mode"], "HTML")
        self.assertNotIn("parse_mode", bodies[1])
        self.assertTrue(bodies[0]["disable_web_page_preview"])


class QuietDigestTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SOKBO_CATEGORIES", None)
        os.environ.pop("SOKBO_DIGEST_HOURS", None)
        self.store, self.journal, self.prefs, self.pipe, self.api, self.sender, self.r = setup_bot()

    def test_parse(self):
        self.assertEqual(dl.parse_quiet("23-07"), (23, 7))
        self.assertEqual(dl.parse_quiet("끄기"), "off")
        self.assertIsNone(dl.parse_quiet("23"))
        self.assertTrue(dl.in_quiet([23, 7], datetime(2026, 12, 20, 1, 0, tzinfo=KST)))
        self.assertFalse(dl.in_quiet([23, 7], datetime(2026, 12, 20, 7, 0, tzinfo=KST)))
        self.assertTrue(dl.in_quiet([1, 5], datetime(2026, 12, 20, 3, 0, tzinfo=KST)))
        self.assertEqual(dl.default_digest_hours(), [8, 20])

    def test_quiet_holds_all_but_urgent_then_flushes(self):
        now = datetime.now().astimezone(dl.KST)
        start, end = now.hour, (now.hour + 2) % 24
        self.assertIn("방해 금지 시간", self.r.on_text(111, f"/quiet {start}-{end}")[0])
        feed(self.store, self.pipe, self.sender, art("[속보] 평범한 소식 하나"), art("[긴급] 지진 발생 규모 6"))
        self.assertEqual([t.split("\n")[0] for _, t, _ in self.api.sent], ["[긴급] 지진 발생 규모 6"])
        self.sender.tick(now)  # 아직 방해 금지 중
        self.assertEqual(len(self.api.sent), 1)
        self.sender.tick(now + timedelta(hours=2, minutes=1))
        self.assertIn("방해 금지 시간 동안 온 속보 1건", self.api.sent[-1][1])
        self.assertIn("평범한 소식 하나", self.api.sent[-1][1])
        self.sender.tick(now + timedelta(hours=2, minutes=2))
        self.assertEqual(len(self.api.sent), 2)  # 다시 보내지 않는다
        self.assertIn("껐어요", self.r.on_text(111, "/quiet 끄기")[0])

    def test_digest(self):
        self.r.on_text(111, "/summary 끄기")
        feed(self.store, self.pipe, self.sender, art("[속보] 국회 예산안 통과"), art("[속보] 서울 대설특보 발령"))
        feed(self.store, self.pipe, self.sender, art("[2보] 국회 예산안 통과…총 700조원 규모", source="뉴시스"))
        now = datetime.now().astimezone(dl.KST)
        n = len(self.api.sent)
        self.sender.tick(now)
        self.assertEqual(len(self.api.sent), n)  # 꺼져 있음
        self.r.on_text(111, f"/summary {now.hour}")
        self.sender.tick(now)
        text = self.api.sent[-1][1]
        self.assertIn("속보 요약", text)
        self.assertNotIn("지금까지", text)
        self.assertIn("소식 2개 · 속보 3건", text)
        self.assertIn("외 1건", text)
        self.assertIn("<a href=", text)
        self.sender.tick(now)
        self.assertEqual(len(self.api.sent), n + 1)  # 같은 시각에 한 번만
        self.assertIn("속보 요약", self.r.on_text(111, "/summary 지금")[0])


if __name__ == "__main__":
    unittest.main()
