"""속보 봇 실행 진입점.

수집(2단계) → 속보 판별·발송문 생성(3단계) → 발송. 발송 채널은 feeds.json의 "senders"로 정한다.
지금은 console(화면)과 file(outbox.log)만 있고, 카카오톡은 제휴 승인 후 4단계에서 붙인다.

사용법:
  python3 main.py            # 90초마다 계속 수집
  python3 main.py --once     # 한 번만 수집하고, 최근 3시간 기사 중 보낼 속보를 출력하고 종료
  python3 main.py --once --raw   # 판별 없이 새로 수집된 기사 전체를 출력
  python3 main.py --check        # 점검용: 최근 3시간 속보를 화면에만 출력 (운영 중인 봇·DB·outbox.log에 영향 없음)
"""

import argparse
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from sokbo.collector import collect_new, load_config  # noqa: E402
from sokbo.env import load_env  # noqa: E402
from sokbo.events import EventStore  # noqa: E402
from sokbo.llm import LLMClient  # noqa: E402
from sokbo.pipeline import Pipeline  # noqa: E402
from sokbo.senders import build_senders, send_all  # noqa: E402
from sokbo.store import Store  # noqa: E402


def run_once(config, store, pipeline, senders, silent: bool = False, raw: bool = False) -> tuple[int, int]:
    new = collect_new(config, store)
    if silent:
        return len(new), 0
    if raw:
        for a in new:
            when = a.published.strftime("%H:%M") if a.published else "--:--"
            print(f"[{when}] {a.source} | {a.title}\n        {a.link}", flush=True)
        return len(new), 0
    messages = pipeline.process(new)
    send_all(senders, messages)
    return len(new), len(messages)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true", help="한 번만 수집")
    p.add_argument("--interval", type=int, default=90, help="수집 간격(초)")
    p.add_argument("--db", default=str(ROOT / "sokbo.db"))
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--raw", action="store_true", help="판별 없이 수집 기사 전체 출력 (--once와 함께)")
    p.add_argument("--check", action="store_true", help="점검용: 임시 DB로 한 번 돌려 화면에만 출력")
    args = p.parse_args()
    if args.check:
        import tempfile
        args.once = True
        args.db = str(Path(tempfile.mkdtemp()) / "check.db")

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    load_env(ROOT / ".env")
    config = load_config(ROOT / "feeds.json")
    store = Store(args.db)
    llm = LLMClient.from_env()
    if llm:
        logging.info("LLM 보조 판단 켜짐 (모델: %s, 하루 최대 %d회)", llm.model, llm.daily_limit)
    pipeline = Pipeline(EventStore(store.db, llm=llm), config.get("rules"))
    senders = build_senders(["console"] if args.check else config.get("senders", ["console", "file"]), ROOT)

    if args.once:
        n, m = run_once(config, store, pipeline, senders, raw=args.raw)
        logging.info("새 기사 %d건, 발송 %d건", n, m)
        return

    # 처음 실행 때는 이미 올라와 있던 기사를 쏟아내지 않도록 기록만 한다.
    n, _ = run_once(config, store, pipeline, senders, silent=True)
    logging.info("시작: 기존 기사 %d건 기록, 이제부터 새 속보만 보냅니다", n)
    while True:
        time.sleep(args.interval)
        try:
            n, m = run_once(config, store, pipeline, senders)
            if n:
                logging.info("새 기사 %d건, 발송 %d건", n, m)
            store.prune()
            pipeline.events.prune(datetime.now().astimezone())
        except Exception:
            logging.exception("수집 루프 오류 (다음 주기에 재시도)")


if __name__ == "__main__":
    main()
