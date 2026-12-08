"""발송 채널: 화면, 파일(outbox.log), 텔레그램, 카카오톡 봇(그룹채팅방)."""

import json
import logging
import os
import urllib.request
from datetime import datetime
from pathlib import Path

from .category import default_categories, wanted
from .kakao_bot import KakaoBotSender  # noqa: F401  (build_senders에서 사용)
from .pipeline import Message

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


class TelegramSender:
    """카카오 승인 전 임시 알림. 환경변수 TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 가 필요하다."""

    API = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(self, token: str | None = None, chat_id: str | None = None):
        self.token = token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "")
        if not self.token or not self.chat_id:
            raise ValueError("TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 를 .env에 넣어 주세요")

    def payload(self, msg: Message) -> dict:
        return {"chat_id": self.chat_id, "text": msg.render(), "disable_web_page_preview": True}

    def send(self, msg: Message) -> None:
        if not wanted(msg, default_categories()):  # .env SOKBO_CATEGORIES 로 거름
            return
        data = json.dumps(self.payload(msg)).encode()
        req = urllib.request.Request(self.API.format(token=self.token), data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            if json.load(resp).get("ok") is not True:
                raise RuntimeError("텔레그램 전송 실패")

def build_senders(names: list[str], root: Path, prefs=None) -> list:
    senders = []
    for name in names:
        if name == "console":
            senders.append(ConsoleSender())
        elif name == "file":
            senders.append(FileSender(root / "outbox.log"))
        elif name == "telegram":
            if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
                senders.append(TelegramSender())
            else:
                log.warning("텔레그램 키가 없어 텔레그램 발송은 건너뜁니다")
        elif name == "kakao":
            if os.environ.get("KAKAO_BOT_TOKEN") and os.environ.get("KAKAO_BOT_GROUP_KEY"):
                senders.append(KakaoBotSender(prefs=prefs))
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
