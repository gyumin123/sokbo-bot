"""카카오톡 봇: 속보를 받을 채팅방 키(botGroupKey) 찾기 + 시험 메시지 보내기.

1) .env 에 KAKAO_BOT_TOKEN 을 넣는다 (앱 관리 페이지 [카카오톡 봇] > [봇]의 봇 인증 토큰).
2) 봇이 돌고 있으면 잠시 멈춘다: sudo systemctl stop sokbo-bot  (같은 봇으로 두 곳이 연결되면 한쪽이 끊김)
3) python3 kakao_bot_setup.py  → 게이트웨이에 연결해 기다린다.
4) 카카오톡에서 봇을 그룹채팅방에 초대하거나, 그 방에서 봇을 멘션해 말을 건다 (예: @속보봇 안녕).
   → 화면에 KAKAO_BOT_GROUP_KEY=... 줄이 나온다. 이 줄을 .env 에 넣고 Ctrl+C 로 끝낸다.
5) python3 kakao_bot_setup.py --test  → 그 방으로 시험 속보를 보낸다.
6) sudo systemctl restart sokbo-bot

주의: 콘솔에 웹훅 URL이 등록돼 있으면 게이트웨이에 연결할 수 없다 (웹훅 삭제).
"""

import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from sokbo.env import load_env  # noqa: E402


def find_rooms(token: str) -> None:
    from sokbo.kakao_bot import GatewayListener
    seen = set()

    def on_event(t, d):
        if t == "READY":
            print("게이트웨이 연결 완료. 카카오톡에서 봇을 방에 초대하거나, 방에서 봇을 멘션해 말을 걸어 주세요.")
            print("(Ctrl+C 로 끝냅니다)\n")
            return
        print(f"이벤트 {t}: {d.get('content', '')[:50]}")
        key = d.get("botGroupKey")
        if key and key not in seen:
            seen.add(key)
            print(f"\n  KAKAO_BOT_GROUP_KEY={key}\n")

    listener = GatewayListener(token, on_event=on_event)
    try:
        listener.run()
    except KeyboardInterrupt:
        print("\n끝냈습니다.")


def send_test() -> None:
    from datetime import datetime
    from sokbo.kakao_bot import KakaoBotSender
    from sokbo.pipeline import Message
    KakaoBotSender().send(Message("breaking", "[속보]", "속보 봇 시험 발송입니다", "속보봇", 0,
                                  datetime.now().astimezone(), "https://github.com/gyumin123/sokbo-bot"))
    print("시험 메시지를 보냈습니다. 카카오톡 채팅방을 확인하세요.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env(ROOT / ".env")
    tok = os.environ.get("KAKAO_BOT_TOKEN")
    if not tok:
        sys.exit(".env 에 KAKAO_BOT_TOKEN 을 먼저 넣어 주세요")
    if "--test" in sys.argv:
        send_test()
    else:
        find_rooms(tok)
