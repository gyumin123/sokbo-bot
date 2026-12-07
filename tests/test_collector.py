import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sokbo import naver, rss  # noqa: E402
from sokbo.models import normalize_link  # noqa: E402
from sokbo.store import Store  # noqa: E402

SAMPLES = Path(__file__).resolve().parent / "samples"


class RssTest(unittest.TestCase):
    def test_parse_rss(self):
        items = rss.parse_feed((SAMPLES / "newsis.xml").read_bytes(), "뉴시스", 1)
        self.assertEqual(len(items), 2)  # 제목 없는 항목은 버림
        a = items[0]
        self.assertEqual(a.title, "[속보] 이스라엘, 하마스 군사부 최고지휘관 살해")
        self.assertEqual(a.source, "뉴시스")
        self.assertEqual(a.published.strftime("%Y-%m-%d %H:%M"), "2026-12-06 18:51")
        self.assertEqual(a.summary, '이스라엘군이 "하마스 지휘관을 제거했다"고 밝혔다.')

    def test_parse_atom_utc_to_kst(self):
        items = rss.parse_feed((SAMPLES / "atom.xml").read_bytes(), "테스트", 9)
        self.assertEqual(items[0].link, "https://www.example-news.kr/a/1")
        self.assertEqual(items[0].published.strftime("%H:%M"), "16:30")  # 07:30Z → 16:30 KST
        self.assertIn("2.50%", items[0].title)  # 숫자는 그대로

    def test_google_news_aggregator(self):
        items = rss.parse_feed((SAMPLES / "googlenews.xml").read_bytes(), "구글뉴스", 2, aggregator=True)
        self.assertEqual(len(items), 1)  # 목록에 없는 매체는 버림
        self.assertEqual(items[0].source, "YTN")  # 출처는 구글이 아니라 언론사
        self.assertEqual(items[0].title, "[속보] 시험 기사 제목")  # " - YTN" 꼬리 제거
        self.assertEqual(items[0].published.strftime("%H:%M"), "16:41")

    def test_parse_date_variants(self):
        self.assertEqual(rss.parse_date("2026-12-07 16:30:00").strftime("%H:%M"), "16:30")
        self.assertIsNone(rss.parse_date("잘못된 날짜"))


class DedupTest(unittest.TestCase):
    def test_normalize_link(self):
        self.assertEqual(
            normalize_link("http://www.newsis.com/view/X?utm_source=rss"),
            normalize_link("https://m.newsis.com/view/X/"),
        )

    def test_store_only_new(self):
        store = Store(":memory:")
        items = rss.parse_feed((SAMPLES / "newsis.xml").read_bytes(), "뉴시스", 1)
        self.assertEqual(len(store.add_new(items)), 2)
        self.assertEqual(len(store.add_new(items)), 0)


class NaverTest(unittest.TestCase):
    def test_source_from_original_link(self):
        data = {"items": [
            {"title": "<b>[속보]</b> 테스트", "originallink": "https://www.yna.co.kr/view/AKR1",
             "link": "https://n.news.naver.com/x", "description": "", "pubDate": "Mon, 07 Dec 2026 16:30:00 +0900"},
            {"title": "모르는 매체", "originallink": "https://unknown.example/1", "link": "", "pubDate": ""},
        ]}
        items = naver.parse_response(data)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "연합뉴스")  # 네이버가 아니라 언론사
        self.assertEqual(items[0].title, "[속보] 테스트")

    def test_search_without_keys_is_noop(self):
        import os
        os.environ.pop("NAVER_CLIENT_ID", None)
        self.assertEqual(naver.search("속보"), [])


if __name__ == "__main__":
    unittest.main()
