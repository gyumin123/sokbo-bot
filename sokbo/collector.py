"""모든 피드를 한 번 돌며 새 기사를 모은다. 한 피드가 실패해도 나머지는 계속한다."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import naver, rss
from .models import Article
from .store import Store

log = logging.getLogger("sokbo.collector")


def load_config(path: str | Path = "feeds.json") -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def collect_all(config: dict) -> list[Article]:
    feeds = config.get("feeds", [])
    results: list[Article] = []

    def one(feed):
        try:
            items = rss.collect_feed(feed)
            log.debug("%s: %d건", feed["source"], len(items))
            return items
        except Exception as e:  # 네트워크·파싱 오류는 해당 피드만 건너뛴다
            log.warning("%s 수집 실패: %s", feed["source"], e)
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        for items in pool.map(one, feeds):
            results.extend(items)

    for q in config.get("naver_queries", []):
        try:
            results.extend(naver.search(q))
        except Exception as e:
            log.warning("네이버 검색(%s) 실패: %s", q, e)

    # 같은 기사가 RSS와 네이버에서 모두 오면 RSS(먼저 나온 것)를 남긴다.
    results.sort(key=lambda a: (a.via != "rss", a.priority))
    return results


def collect_new(config: dict, store: Store) -> list[Article]:
    """처음 보는 기사 (아직 기록하지 않음: 처리·발송 뒤 store.mark_seen 으로 기록한다)."""
    new = store.unseen(collect_all(config))
    new.sort(key=lambda a: (a.published is None, a.published))
    return new
