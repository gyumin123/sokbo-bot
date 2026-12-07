"""텔레그램 채팅 ID 찾기 + 시험 메시지 보내기.

1) .env 에 TELEGRAM_BOT_TOKEN 을 넣는다.
2) 텔레그램에서 내 봇에게 아무 메시지나 하나 보낸다 (또는 봇을 넣은 그룹에서 한 마디).
3) python3 telegram_setup.py        → 채팅 ID 목록 출력
4) .env 에 TELEGRAM_CHAT_ID 를 넣고 python3 telegram_setup.py --test → 시험 메시지 발송
"""

import json
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from sokbo.env import load_env  # noqa: E402

load_env(ROOT / ".env")
token = os.environ.get("TELEGRAM_BOT_TOKEN")
if not token:
    sys.exit(".env 에 TELEGRAM_BOT_TOKEN 을 먼저 넣어 주세요")

if "--test" in sys.argv:
    from datetime import datetime
    from sokbo.pipeline import Message
    from sokbo.senders import TelegramSender
    TelegramSender().send(Message("breaking", "[속보]", "속보 봇 시험 발송입니다", "속보봇", 0,
                                  datetime.now().astimezone(), "https://github.com/gyumin123/sokbo-bot"))
    print("시험 메시지를 보냈습니다. 텔레그램을 확인하세요.")
else:
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=10) as r:
        updates = json.load(r).get("result", [])
    chats = {}
    for u in updates:
        m = u.get("message") or u.get("channel_post") or {}
        c = m.get("chat")
        if c:
            chats[c["id"]] = c.get("title") or c.get("first_name") or c.get("username")
    if not chats:
        print("받은 메시지가 없습니다. 텔레그램에서 봇에게 메시지를 하나 보낸 뒤 다시 실행하세요.")
    for cid, name in chats.items():
        print(f"TELEGRAM_CHAT_ID={cid}    ({name})")
