"""텔레그램 채팅 ID 찾기 + 시험 메시지 보내기.

1) .env 에 TELEGRAM_BOT_TOKEN 을 넣는다.
2) 텔레그램에서 내 봇에게 아무 메시지나 하나 보낸다 (그룹은 /start@봇이름, 채널은 봇을 관리자로 넣고 글 하나).
3) python3 telegram_setup.py        → 채팅 ID 목록 출력
4) .env 에 TELEGRAM_CHAT_ID 를 넣고 python3 telegram_setup.py --test → 시험 메시지 발송 (모든 채팅에)
봇이 실행 중이면 먼저 sudo systemctl stop sokbo-bot (같은 토큰으로 메시지를 두 곳에서 받을 수 없다).
"""

import os
import sys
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
    from sokbo.telegram_bot import TelegramAPI, TelegramError
    api = TelegramAPI(token)
    try:
        me = api.call("getMe")
        print(f"봇: @{me.get('username')} ({me.get('first_name')})")
        updates = api.call("getUpdates", {"allowed_updates": ["message", "channel_post", "my_chat_member"]})
    except TelegramError as e:
        if e.code == 409:
            sys.exit("다른 곳에서 이 봇의 메시지를 받고 있습니다. sudo systemctl stop sokbo-bot 후 다시 실행하세요.")
        if e.code == 401:
            sys.exit("토큰이 틀렸습니다. @BotFather 에서 받은 TELEGRAM_BOT_TOKEN 을 다시 확인하세요.")
        raise
    chats = {}
    for u in updates:
        m = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        c = m.get("chat")
        if c:
            name = c.get("title") or c.get("first_name") or c.get("username") or ""
            chats[c["id"]] = f"{name}, {c.get('type')}"
    if not chats:
        print("받은 메시지가 없습니다. 텔레그램에서 봇에게 메시지를 하나 보낸 뒤 다시 실행하세요.\n"
              "(그룹은 봇을 초대한 뒤 /start@봇이름 을 보내고, 채널은 봇을 관리자로 넣은 뒤 글을 하나 올립니다)")
    for cid, name in chats.items():
        print(f"TELEGRAM_CHAT_ID={cid}    ({name})")
    if len(chats) > 1:
        print("여러 곳에 보내려면 쉼표로 이어 씁니다. 예: TELEGRAM_CHAT_ID=" + ",".join(str(c) for c in chats))
