"""발송 채널. 지금은 화면 출력과 파일 기록만 있고, 카카오톡은 제휴 승인 후 4단계에서 채운다."""

import logging
from datetime import datetime
from pathlib import Path

from .pipeline import Message

log = logging.getLogger("sokbo.send")


class ConsoleSender:
    def send(self, msg: Message) -> None:
        print(msg.render() + "\n", flush=True)


class FileSender:
    """발송 기록(outbox.log). 실제 발송 채널과 함께 써서 무엇을 보냈는지 남긴다."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def send(self, msg: Message) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(f"=== {datetime.now().astimezone():%Y-%m-%d %H:%M:%S} ({msg.kind})\n{msg.render()}\n\n")


class KakaoBotSender:
    """카카오톡 봇 API 메시지 전송. 제휴 승인 후 토큰과 채팅방 정보를 받아 구현한다."""

    def __init__(self, *_, **__):
        raise NotImplementedError("카카오 제휴 승인 후 구현 예정 (4단계)")


def build_senders(names: list[str], root: Path) -> list:
    senders = []
    for name in names:
        if name == "console":
            senders.append(ConsoleSender())
        elif name == "file":
            senders.append(FileSender(root / "outbox.log"))
        elif name == "kakao":
            senders.append(KakaoBotSender())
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
