"""환율·주식 시황은 항목마다 하루 한 번, 오전에만 보내는지."""

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sokbo.events import EventStore  # noqa: E402
from sokbo.journal import Journal  # noqa: E402
from sokbo.market import items  # noqa: E402
from sokbo.models import Article  # noqa: E402
from sokbo.pipeline import Pipeline  # noqa: E402

KST = timezone(timedelta(hours=9))
RULES = json.loads((ROOT / "feeds.json").read_text(encoding="utf-8"))["rules"]
KOSPI = "[속보] 코스피, 27.23포인트(0.53%) 오른 5200.64 출발"
KOSDAQ = "[속보] 코스닥, 1.38포인트(0.19%) 오른 745.65 출발"


class ItemsTest(unittest.TestCase):
    def test_market_news(self):
        for title, want in [
            ("코스피, 27.23포인트(0.53%) 오른 5200.64 출발", {"코스피"}),
            ("코스피·코스닥 동반 하락 출발", {"코스피", "코스닥"}),
            ("뉴욕증시 급락에 코스피 2% 하락 출발", {"코스피"}),
            ("원/달러 환율 1480.5원 출발", {"환율"}),
            ("환율, 장중 1500원 돌파", {"환율"}),
            ("달러당 1,480원대", {"환율"}),
            ("엔/달러 환율 160엔 돌파", {"엔화 환율"}),
            ("뉴욕증시, 일제히 상승 마감", {"뉴욕증시"}),
            ("외국인 매도 폭탄…코스피 3% 급락", {"코스피"}),
            ("유가증권시장 매도 사이드카 발동", {"코스피"}),
            ("삼성전자 주가 장중 20만원 돌파", {"증시·주가"}),
        ]:
            self.assertEqual(items(title), want, title)

    def test_other_news(self):
        for title in ["美, 한국 환율조작국 지정", "검찰, 코스피 상장사 3곳 압수수색", "주가조작 일당 5명 구속…1000억원 챙겨",
                      "한은, 기준금리 0.25%p 인상…코스피 급락", "대통령 탄핵안 가결…환율 1500원 돌파",
                      "경기 공장 화재…3명 사망", "수출 3% 상승"]:
            self.assertEqual(items(title), set(), title)


class MarketDailyTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.p = Pipeline(EventStore(self.db), RULES)

    def send(self, hhmm, *titles, day=23, published=None, p=None):
        h, m = map(int, hhmm.split(":"))
        now = datetime(2026, 12, day, h, m, tzinfo=KST)
        arts = []
        for t in titles:
            title, source = t if isinstance(t, tuple) else (t, "뉴시스")
            arts.append(Article(title=title, source=source, link=f"https://ex.kr/{day}{hhmm}{len(arts)}",
                                published=published or now, priority=1))
        return (p or self.p).process(arts, now)

    def test_once_per_item_then_silent_until_tomorrow(self):
        self.assertEqual(len(self.send("09:01", KOSPI)), 1)
        self.assertEqual(len(self.send("09:02", KOSDAQ)), 1)
        self.assertEqual(len(self.send("09:03", "[속보] 원/달러 환율 1480.5원 출발")), 1)
        self.assertEqual(self.send("10:30", "[속보] 코스피 5300 돌파", "[긴급] 코스닥 급락"), [])
        self.assertEqual(self.send("15:31", "[속보] 코스피, 3.21포인트(0.06%) 내린 5150.48에 마감",
                                   "[속보] 환율 1490원 마감", "[2보] 코스닥 746.92 마감"), [])
        self.assertEqual(len(self.send("09:01", KOSPI, KOSDAQ, day=24)), 2)

    def test_afternoon_only_is_not_sent(self):
        self.assertEqual(self.send("14:00", "[속보] 코스피 5300 돌파"), [])
        self.assertEqual(self.send("02:00", "[속보] 원/달러 환율 1480원 마감"), [])  # 새벽 기사가 그날 몫을 쓰지 않는다
        # 오전 기사라도 오후에 뒤늦게 수집되면 보내지 않는다
        self.assertEqual(self.send("12:30", KOSPI, published=datetime(2026, 12, 23, 11, 0, tzinfo=KST)), [])

    def test_same_cycle_grouped(self):
        msgs = self.send("09:01", (KOSPI, "뉴시스"), ("[속보] 코스피 27.23포인트(0.53%) 오른 5200.64 출발", "연합뉴스"))
        self.assertEqual([m.others for m in msgs], [1])
        self.assertIn("- 출처: 뉴시스 외 1곳", msgs[0].render())

    def test_survives_restart(self):
        self.send("09:01", KOSPI)
        again = Pipeline(EventStore(self.db), RULES)
        self.assertEqual(self.send("09:30", "[속보] 코스피 5300 돌파", p=again), [])

    def test_correction_only_for_sent(self):
        self.send("09:01", KOSPI)
        msgs = self.send("09:10", "[정정] 코스피, 27.23포인트(0.53%) 오른 5210.64 출발")
        self.assertEqual([m.label for m in msgs], ["[정정]"])
        self.assertEqual(self.send("14:00", "[정정] 코스피, 27.25포인트(0.53%) 오른 5201.64 마감"), [])

    def test_other_breaking_unaffected(self):
        self.send("09:01", KOSPI)
        self.assertEqual(len(self.send("15:00", "[속보] 美, 한국 환율조작국 지정", "[속보] 경기 공장 화재…3명 사망")), 2)

    def test_off_by_default(self):
        p = Pipeline(EventStore(sqlite3.connect(":memory:")))
        self.assertEqual(len(self.send("14:00", "[속보] 코스피 5300 돌파", p=p)), 1)

    def test_reason_recorded(self):
        with tempfile.TemporaryDirectory() as d:
            j = Journal(str(Path(d) / "j.db"))
            p = Pipeline(EventStore(self.db), RULES, journal=j)
            self.send("09:01", KOSPI, p=p)
            self.send("09:30", "[속보] 코스피 5300 돌파", p=p)
            self.send("14:00", "[속보] 환율 1490원 돌파", p=p)
            self.assertEqual([r[0] for r in j.db.execute("SELECT reason FROM decisions ORDER BY id")],
                             ["sent", "market_daily", "market_hours"])
            j.db.close()


if __name__ == "__main__":
    unittest.main()
