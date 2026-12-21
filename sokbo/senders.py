"""발송 채널: 화면, 파일(outbox.log), 텔레그램, 카카오톡 봇(그룹채팅방)."""

import logging
import os
from datetime import datetime
from pathlib import Path

from .kakao_bot import KakaoBotSender  # noqa: F401  (build_senders에서 사용)
from .pipeline import Message
from .telegram_bot import TelegramSender  # noqa: F401  (build_senders에서 사용)

log = logging.getLogger("sokbo.send")


class ConsoleSender:
    def send(self, msg: Message) -> None:
        print(msg.render() + "\n", flush=True)


class FileSender:
    """발송 기록(outbox.log). 실제 발송 채널과 함께 써서 무엇을 보냈는지 남긴다.
    파일이 max_bytes(기본 1MB)를 넘으면 outbox.log.1 로 바꾸고 새로 시작한다 (최대 2MB만 차지)."""

    def __init__(self, path: str | Path, max_bytes: int = 1_000_000):
        self.path = Path(path)
        self.max_bytes = max_bytes

    def send(self, msg: Message) -> None:
        if self.path.exists() and self.path.stat().st_size >= self.max_bytes:
            self.path.replace(self.path.with_name(self.path.name + ".1"))
        with self.path.open("a", encoding="utf-8") as f:
            cat = f", {msg.category}" if msg.category else ""
            f.write(f"=== {datetime.now().astimezone():%Y-%m-%d %H:%M:%S} ({msg.kind}{cat})\n{msg.render()}\n\n")


def build_senders(names: list[str], root: Path, prefs=None, mute_filter=None, journal=None, delivery=None) -> list:
    senders = []
    for name in names:
        if name == "console":
            senders.append(ConsoleSender())
        elif name == "file":
            senders.append(FileSender(root / "outbox.log"))
        elif name == "telegram":
            if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
                tg = TelegramSender(prefs=prefs, mute_filter=mute_filter, journal=journal, delivery=delivery)
                tg.outbox = root / "outbox.log"
                tg.env_path = root / ".env"
                senders.append(tg)
            else:
                log.warning("텔레그램 키가 없어 텔레그램 발송은 건너뜁니다")
        elif name == "kakao":
            if os.environ.get("KAKAO_BOT_TOKEN") and os.environ.get("KAKAO_BOT_GROUP_KEY"):
                senders.append(KakaoBotSender(prefs=prefs, mute_filter=mute_filter))
            else:
                log.warning("카카오톡 봇 키가 없어 카카오톡 발송은 건너뜁니다")
        else:
            raise ValueError(f"알 수 없는 발송 채널: {name}")
    return senders


def send_all(senders: list, messages: list[Message]) -> None:
    for msg in messages:
        for s in senders:
            try:
                s.send(msg)
            except Exception:
                log.exception("%s 발송 실패", type(s).__name__)
