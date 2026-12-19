"""카카오톡 봇 API (그룹채팅방에 봇이 먼저 메시지 보내기 + 멘션에 답하기).

문서: https://developers.kakao.com/docs/ko/bot/rest-api , https://developers.kakao.com/docs/ko/bot/gateway (2026-12-08 확인)
- 메시지 전송 API: POST /v1/bot/send_message (botGroupKey + SkillResponse), 하루 1,000건
- 메시지 콜백 API: POST /v1/bot/callback (사용자 멘션 등에 5분 안에 답장)
- 게이트웨이: wss://bot-gateway.kakao.com/gateway 로 채팅방 이벤트(멘션·입장)를 받는다

심사 가이드에 맞춰 말풍선은 짧게, URL은 본문에 쓰지 않고 '기사 보기' 버튼으로 연결한다.
"""

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque

from .category import CATEGORIES, RoomPrefs, apply_choice, default_categories, wanted
from .mute import MuteFilter, MuteList, parse_intent, parse_keywords
from .mute import describe as describe_mutes
from .pipeline import Message

log = logging.getLogger("sokbo.kakao")

API = "https://kapi.kakao.com"
GATEWAY = "wss://bot-gateway.kakao.com/gateway"
TITLE_MAX = 50      # TextCard title 최대 50자
CARD_MAX = 400      # TextCard title+description 최대 400자

HELP_TEXT = ("국내 언론사의 [속보]를 골라 이 방에 바로 알려 드려요.\n\n"
             "• 분야: 받을 분야 보기·고르기 (예: 분야 정치 경제)\n"
             "• 최근 속보: 방금 보낸 속보 3건 다시 보기\n"
             "• 제외: 받지 않을 키워드 보기·추가 (예: 제외 손흥민, 제외해제 손흥민, \"손흥민 소식 그만\")\n"
             "• 출처는 기사를 쓴 언론사, 시각은 기사 발행 시각이에요.")
WELCOME_TEXT = ("안녕하세요! 어떤 분야의 속보를 받을까요?\n"
                "아래 분야를 누르면 켜지고, 한 번 더 누르면 꺼져요. 고르기 전에는 전체를 보내요.")
PICK_HINT = "누르면 켜고 끌 수 있어요. [긴급]과 분야를 알 수 없는 속보는 항상 보내요."


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n - 1] + "…"


def card(msg: Message) -> dict:
    """속보 한 건 → TextCard 말풍선 (제목 한 줄 + 출처·시각 + 기사 보기 버튼)."""
    head = f"{msg.label} {msg.core}"
    title = _cut(head, TITLE_MAX)
    lines = []
    if title != head:  # 제목이 잘렸으면 전체 내용을 설명에 한 번 더
        lines.append(msg.core)
    if msg.kind == "correction" and msg.previous:
        lines.append(f"바뀐 내용: {msg.previous} → {msg.core}")
    src = msg.source + (f" 외 {msg.others}곳" if msg.others else "")
    cat = f"{msg.category} · " if msg.category else ""
    lines.append(f"{cat}{src} · {msg.published.strftime('%m-%d %H:%M')}")
    desc = "\n".join(lines)
    desc = _cut(desc, CARD_MAX - len(title))
    c = {"title": title, "description": desc}
    if msg.link.startswith(("http://", "https://")):
        c["buttons"] = [{"action": "webLink", "label": "기사 보기", "webLinkUrl": msg.link}]
    return {"textCard": c}


def skill(*outputs: dict, quick: list[dict] | None = None) -> dict:
    t = {"outputs": list(outputs)}
    if quick:
        t["quickReplies"] = quick
    return {"version": "2.0", "template": t}


def category_picker() -> list[dict]:
    """분야 바로가기 버튼 (전체 + 9개 = 10개, 바로가기 최대 개수)."""
    return [{"label": "전체", "action": "message", "messageText": "분야 전체"}] + [
        {"label": c, "action": "message", "messageText": f"분야 {c}"} for c in CATEGORIES]


def describe(cats: list[str]) -> str:
    return "전체" if not cats else ", ".join(cats)


def text(s: str) -> dict:
    return {"simpleText": {"text": s}}


class KakaoAPI:
    def __init__(self, token: str):
        self.token = token

    def _post(self, path: str, body: dict, headers: dict | None = None) -> dict:
        req = urllib.request.Request(API + path, data=json.dumps(body).encode(), headers={
            "Authorization": f"KakaoAK {self.token}", "Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"카카오톡 봇 API 실패 {path} (HTTP {e.code}): {detail}") from None

    def send_message(self, group_key: str, skill_response: dict) -> dict:
        r = self._post("/v1/bot/send_message", {"botGroupKey": group_key, "skillResponse": skill_response})
        if r.get("sendCount", 0) < 1 or r.get("errorCount", 0):
            raise RuntimeError(f"카카오톡 봇 전송 실패: {r}")
        return r

    def callback(self, callback_token: str, skill_response: dict) -> dict:
        return self._post("/v1/bot/callback", {"skillResponse": skill_response},
                          {"X-Bot-Callback-Token": callback_token})


class KakaoBotSender:
    """봇이 초대된 그룹채팅방(KAKAO_BOT_GROUP_KEY, 쉼표로 여러 개)에 속보를 보낸다."""

    def __init__(self, token: str | None = None, group_keys: list[str] | str | None = None, api=None,
                 prefs: RoomPrefs | None = None, mute_filter: MuteFilter | None = None):
        token = token or os.environ.get("KAKAO_BOT_TOKEN", "")
        keys = group_keys if group_keys is not None else os.environ.get("KAKAO_BOT_GROUP_KEY", "")
        if isinstance(keys, str):
            keys = keys.split(",")
        self.group_keys = [k.strip() for k in keys if k.strip()]
        if not token or not self.group_keys:
            raise ValueError("KAKAO_BOT_TOKEN, KAKAO_BOT_GROUP_KEY 를 .env에 넣어 주세요")
        self.api = api or KakaoAPI(token)
        self.prefs = prefs
        self.mutes = MuteList(prefs)
        self.mute_filter = mute_filter or MuteFilter()
        self.recent: deque[Message] = deque(maxlen=3)

    def categories(self, key: str) -> list[str]:
        """이 방이 받을 분야. 방에서 고른 적 없으면 .env 기본값 (빈 목록 = 전체)."""
        saved = self.prefs.get(key) if self.prefs else None
        return saved if saved is not None else default_categories()

    def send(self, msg: Message) -> None:
        failed = 0
        for key in self.group_keys:
            if not wanted(msg, self.categories(key)):
                continue
            hit = self.mute_filter.blocked(msg.core, self.mutes.get(key))
            if hit:
                log.info("카카오톡 방 %s…: 받지 않을 키워드 '%s'에 걸려 보내지 않음: %s", key[:6], hit, msg.core)
                continue
            try:
                self.api.send_message(key, skill(card(msg)))
            except Exception as e:
                log.error("%s (방 %s…)", e, key[:6])
                failed += 1
        if failed:
            raise RuntimeError(f"카카오톡 봇: {failed}/{len(self.group_keys)}개 방 전송 실패")
        self.recent.append(msg)


class Responder:
    """멘션·입장 이벤트에 대한 답장 내용 (심사 가이드: 웰컴 메시지, 빈 발화엔 도움말)."""

    def __init__(self, recent=lambda: [], prefs: RoomPrefs | None = None, llm=None):
        self.recent = recent
        self.prefs = prefs
        self.mutes = MuteList(prefs)
        self.llm = llm

    def mute_reply(self, room: str, action: str, keywords: list[str]) -> dict:
        """받지 않을 키워드 보기(view)·추가(add)·지우기(remove)."""
        if action == "add" and keywords:
            new = self.mutes.add(room, keywords) if room else []
            head = (f"앞으로 '{', '.join(new)}' 관련 속보는 보내지 않을게요.\n" if new
                    else f"'{', '.join(keywords)}'은(는) 이미 빼 두었어요.\n")
        elif action == "remove" and keywords:
            gone = self.mutes.remove(room, keywords) if room else []
            head = (f"'{', '.join(gone)}' 관련 속보를 다시 보내 드릴게요.\n" if gone
                    else f"'{', '.join(keywords)}'은(는) 받지 않을 키워드에 없어요.\n")
        else:
            head = ""
        kws = self.mutes.get(room) if room else []
        quick = [{"action": "message", "label": _cut("❌ " + k, 14), "messageText": f"제외해제 {k}"}
                 for k in kws[:10]]
        return skill(text(head + f"받지 않는 키워드: {describe_mutes(kws)}\n"
                          "예: '제외 손흥민', '제외해제 손흥민', '손흥민 소식 그만'"), quick=quick or None)

    def current(self, room: str) -> list[str]:
        saved = self.prefs.get(room) if (self.prefs and room) else None
        return saved if saved is not None else default_categories()

    def choose(self, room: str, content: str) -> dict:
        """'분야' → 지금 설정 보기, '분야 전체' → 전체, '분야 정치' → 정치 켜기/끄기, '분야 정치 경제' → 그대로 설정."""
        arg = content.split("분야", 1)[1].strip()
        cats = self.current(room)
        if arg:
            cats = apply_choice(cats, arg)
            if cats is None:
                return skill(text("모르는 분야예요. 고를 수 있는 분야: " + ", ".join(CATEGORIES)),
                             quick=category_picker())
            if self.prefs and room:
                self.prefs.set(room, cats)
        return skill(text(f"지금 받는 분야: {describe(cats)}\n{PICK_HINT}"), quick=category_picker())

    def reply(self, event: str, d: dict) -> dict | None:
        room = d.get("botGroupKey", "")
        if event == "ENTRANCE":
            return skill({"textCard": {"title": "속보봇", "description": WELCOME_TEXT, "buttons": [
                {"action": "guide", "label": "도움말"},
                {"action": "message", "label": "최근 속보", "messageText": "최근 속보"}]}},
                quick=category_picker())
        if event != "MESSAGE_CREATE":
            return None
        content = d.get("content", "")
        m = re.match(r"(?:@\S+\s*)?제외\s*(해제|취소)?(?:\s+(.*)|$)", content.strip())
        if m:
            arg = (m.group(2) or "").strip()
            if not arg or arg in ("목록", "보기", "리스트"):
                return self.mute_reply(room, "view", [])
            return self.mute_reply(room, "remove" if m.group(1) else "add", parse_keywords(arg))
        if "분야" in content:
            return self.choose(room, content)
        if "최근" in content:
            items = list(self.recent())[::-1]
            if not items:
                return skill(text("아직 보낸 속보가 없어요. 새 속보가 나오면 바로 알려 드릴게요."))
            return skill(*[card(m) for m in items[:3]])
        said = re.sub(r"^(?:@\S+\s*)+", "", content.strip())
        intent = parse_intent(said, self.llm) if said else None
        if intent and intent[0] in ("add", "remove"):  # 관심 키워드는 아직 텔레그램에서만
            return self.mute_reply(room, *intent)
        return skill(text(HELP_TEXT))


class GatewayListener:
    """게이트웨이에 연결해 이벤트를 받고, 끊기면 다시 연결한다 (지수 백오프, 최대 30초)."""

    def __init__(self, token: str, responder: Responder | None = None, on_event=None, api=None):
        self.token = token
        self.responder = responder or Responder()
        self.on_event = on_event
        self.api = api or KakaoAPI(token)
        self.session_id = None
        self.seq = 0
        self._stop = threading.Event()

    def handle(self, frame: dict) -> None:
        if frame.get("s") is not None:
            self.seq = frame["s"]
        if frame.get("op") != 0:
            return
        t, d = frame.get("t", ""), frame.get("d") or {}
        if self.on_event:
            self.on_event(t, d)
        cb = d.get("callbackToken")
        if not cb:
            return
        resp = self.responder.reply(t, d)
        if resp:
            try:
                self.api.callback(cb, resp)
            except Exception as e:
                log.warning("카카오톡 봇 답장 실패: %s", e)

    def _connect_once(self) -> None:
        from .ws import WebSocket
        ws = WebSocket(GATEWAY)
        try:
            hello = json.loads(ws.recv_text())
            interval = hello.get("d", {}).get("heartbeat_interval", 41250) / 1000 * 0.9
            if self.session_id:
                ws.send_text(json.dumps({"op": 6, "d": {"token": self.token, "session_id": self.session_id,
                                                        "seq": self.seq}}))
            else:
                ws.send_text(json.dumps({"op": 2, "d": {"token": self.token}}))
            beat_stop = threading.Event()

            def beat():
                while not beat_stop.wait(interval):
                    try:
                        ws.send_text(json.dumps({"op": 1}))
                    except OSError:
                        return
            threading.Thread(target=beat, daemon=True).start()
            try:
                while not self._stop.is_set():
                    f = json.loads(ws.recv_text())
                    if f.get("op") == 3:
                        self.session_id = f.get("d", {}).get("session_id")
                        self.seq = 0
                        log.info("카카오톡 봇 게이트웨이 연결됨")
                        if self.on_event:
                            self.on_event("READY", f.get("d", {}))
                    else:
                        self.handle(f)
            finally:
                beat_stop.set()
        finally:
            ws.close()

    def run(self) -> None:
        from .ws import Closed
        delay = 1
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._connect_once()
            except Closed as e:
                if e.code in (4001, 4003, 4004):
                    log.error("카카오톡 봇 게이트웨이 중단 (close %s): 4001=토큰 오류, 4004=같은 봇이 다른 곳에 연결됨",
                              e.code)
                    return
                if e.code == 4009:
                    self.session_id = None
                log.warning("카카오톡 봇 게이트웨이 끊김 (close %s), 다시 연결합니다", e.code)
            except Exception as e:
                log.warning("카카오톡 봇 게이트웨이 연결 실패: %s", e)
            if time.monotonic() - started > 60:
                delay = 1
            self._stop.wait(delay)
            delay = min(delay * 2, 30)

    def start(self) -> threading.Thread:
        th = threading.Thread(target=self.run, name="kakao-gateway", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop.set()
