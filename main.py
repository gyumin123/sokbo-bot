"""속보 봇 실행 진입점.

수집(2단계) → 속보 판별·발송문 생성(3단계) → 발송. 발송 채널은 feeds.json의 "senders"로 정한다.
console(화면), file(outbox.log), telegram, kakao(카카오톡 봇 그룹채팅방)를 쓸 수 있다.

사용법:
  python3 main.py            # 60초(feeds.json interval_seconds)마다 계속 수집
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

from sokbo.category import Categorizer, RoomPrefs, default_categories  # noqa: E402
from sokbo.collector import collect_new, load_config  # noqa: E402
from sokbo.env import load_env  # noqa: E402
from sokbo.delivery import Delivery  # noqa: E402
from sokbo.events import EventStore  # noqa: E402
from sokbo.journal import Journal  # noqa: E402
from sokbo.llm import LLMClient  # noqa: E402
from sokbo.mute import MuteFilter  # noqa: E402
from sokbo.pipeline import Pipeline  # noqa: E402
from sokbo.senders import build_senders, send_all  # noqa: E402
from sokbo.store import Store  # noqa: E402


PROCESS_RETRY_MAX = 3  # 판단 중 오류가 이만큼 이어지면 그 기사들은 건너뛴다 (한 기사 때문에 봇이 멈추지 않게)
_process_failures = 0


def run_once(config, store, pipeline, senders, silent: bool = False, raw: bool = False) -> tuple[int, int]:
    """한 주기. 기사는 판단·발송이 끝난 뒤에 '본 기사'로 기록한다.
    판단 중 오류가 나면 기록하지 않아 다음 주기에 다시 처리한다."""
    global _process_failures
    new = collect_new(config, store)
    if silent or raw:
        if raw:
            for a in new:
                when = a.published.strftime("%H:%M") if a.published else "--:--"
                print(f"[{when}] {a.source} | {a.title}\n        {a.link}", flush=True)
        store.mark_seen(new)
        return len(new), 0
    try:
        messages = pipeline.process(new)
    except Exception:
        _process_failures += 1
        if _process_failures < PROCESS_RETRY_MAX:
            logging.error("속보 판단 오류 (%d/%d): 기사 %d건을 다음 주기에 다시 처리합니다",
                              _process_failures, PROCESS_RETRY_MAX, len(new))
            raise
        logging.error("속보 판단 오류가 %d번 이어져 기사 %d건을 건너뜁니다: %s", _process_failures, len(new),
                          " / ".join(a.title for a in new[:5]))
        _process_failures = 0
        store.mark_seen(new)
        raise
    _process_failures = 0
    send_all(senders, messages)
    store.mark_seen(new)
    return len(new), len(messages)


def start_kakao_listener(senders, prefs=None, llm=None) -> None:
    """카카오톡 봇이 멘션·초대에 답하도록 게이트웨이에 연결한다 (KAKAO_BOT_LISTEN=0 이면 끔)."""
    import os
    from sokbo.kakao_bot import GatewayListener, KakaoBotSender, Responder
    token = os.environ.get("KAKAO_BOT_TOKEN")
    if not token or os.environ.get("KAKAO_BOT_LISTEN", "1") == "0":
        return
    kakao = next((s for s in senders if isinstance(s, KakaoBotSender)), None)

    def on_event(t, d):
        if d.get("botGroupKey"):
            logging.info("카카오톡 봇 이벤트 %s (방 키 %s)", t, d["botGroupKey"])

    GatewayListener(token, Responder(lambda: kakao.recent if kakao else [], prefs, llm=llm), on_event).start()


def start_telegram_listener(senders, prefs=None, llm=None, journal=None) -> None:
    """텔레그램 봇이 /category·/recent 명령과 분야 버튼에 답하도록 롱폴링을 켠다 (TELEGRAM_LISTEN=0 이면 끔)."""
    import os
    from sokbo.telegram_bot import Responder, TelegramAPI, TelegramSender, UpdateListener
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token or os.environ.get("TELEGRAM_LISTEN", "1") == "0":
        return
    tg = next((s for s in senders if isinstance(s, TelegramSender)), None)
    if tg is None:  # feeds.json senders에 telegram이 없거나 채팅 ID가 없으면 답장도 켜지 않는다
        return
    UpdateListener(TelegramAPI(token), Responder(lambda: tg.recent, prefs, lambda: tg.chat_ids, llm=llm,
                                                 journal=journal, outbox=ROOT / "outbox.log"),
                   on_migrate=tg.migrate).start()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true", help="한 번만 수집")
    p.add_argument("--interval", type=int, default=60, help="수집 간격(초). feeds.json의 interval_seconds가 있으면 그 값")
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
    if config.get("interval_seconds"):
        args.interval = int(config["interval_seconds"])
    prefs = RoomPrefs(ROOT / "room_prefs.json")
    journal = Journal(args.db)      # 판단 기록(/why)과 오판 신고
    if llm:
        llm.examples = journal.examples  # 최근 오판 신고를 AI 판단 예시로 함께 보여 준다
    pipeline = Pipeline(EventStore(store.db, llm=llm), config.get("rules"), categorize=Categorizer(llm),
                        journal=journal)
    logging.info("분야 분류: %s, 기본으로 받는 분야: %s", "LLM" if llm else "키워드 규칙",
                 ", ".join(default_categories()) or "전체")
    senders = build_senders(["console"] if args.check else config.get("senders", ["console", "file"]), ROOT,
                            prefs=prefs, mute_filter=MuteFilter(llm), journal=journal,
                            delivery=Delivery(args.db))

    if args.once:
        n, m = run_once(config, store, pipeline, senders, raw=args.raw)
        logging.info("새 기사 %d건, 발송 %d건", n, m)
        return

    start_kakao_listener(senders, prefs, llm)
    start_telegram_listener(senders, prefs, llm, journal)

    # 처음 설치했을 때(빈 DB)만 이미 올라와 있던 기사를 쏟아내지 않도록 기록만 한다.
    # 재시작(업데이트 등)일 때는 꺼져 있던 사이 나온 속보도 평소처럼 판단해 보낸다
    # (3시간 기준과 이미 보낸 사건 기록이 그대로 있어 옛 기사·중복은 걸러진다).
    first = True
    if store.is_empty():
        n, _ = run_once(config, store, pipeline, senders, silent=True)
        logging.info("처음 실행: 기존 기사 %d건 기록, 이제부터 새 속보만 보냅니다", n)
        first = False
    else:
        logging.info("다시 시작: 꺼져 있던 사이 나온 속보부터 확인합니다")
    while True:
        if not first:
            time.sleep(args.interval)
        first = False
        try:
            n, m = run_once(config, store, pipeline, senders)
            if n:
                logging.info("새 기사 %d건, 발송 %d건", n, m)
        except Exception:
            logging.exception("수집 루프 오류 (다음 주기에 재시도)")
        try:  # 수집에 오류가 나도 모아 둔 속보·재전송·요약은 보낸다
            for s in senders:  # 실패한 발송 다시 보내기, 방해 금지 끝난 채팅에 모아 둔 속보, 요약 시각이면 요약
                if hasattr(s, "tick"):
                    s.tick()
            store.prune()
            pipeline.events.prune(datetime.now().astimezone())
            journal.prune()
        except Exception:
            logging.exception("발송 정리 작업 오류 (다음 주기에 재시도)")


if __name__ == "__main__":
    main()
