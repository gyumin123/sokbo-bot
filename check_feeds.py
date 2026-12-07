"""feeds.json의 RSS 주소가 실제로 받아지는지 점검한다.

사용법: python3 check_feeds.py
각 피드마다 OK/FAIL, 기사 수, 가장 최근 기사 시각과 제목을 출력한다.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sokbo import rss  # noqa: E402
from sokbo.collector import load_config  # noqa: E402


def main() -> int:
    config = load_config(Path(__file__).resolve().parent / "feeds.json")
    failed = 0
    for feed in config["feeds"]:
        try:
            items = rss.collect_feed(feed)
            dated = [a for a in items if a.published]
            latest = max(dated, key=lambda a: a.published) if dated else (items[0] if items else None)
            when = latest.published.strftime("%m-%d %H:%M") if latest and latest.published else "시각없음"
            title = latest.title[:40] if latest else "-"
            status = "OK  " if items else "EMPTY"
            if not items:
                failed += 1
            print(f"{status} {feed['source']:<8} {len(items):>3}건  최신 {when}  {title}")
        except Exception as e:
            failed += 1
            print(f"FAIL {feed['source']:<8} {feed['url']}  ({type(e).__name__}: {e})")
    print(f"\n{len(config['feeds']) - failed}/{len(config['feeds'])}개 피드 정상")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
