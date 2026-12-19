"""텔레그램 봇 (카카오톡 봇 승인 전까지 쓰는 발송 채널).

문서: https://core.telegram.org/bots/api
- 발송: sendMessage (chat_id + text). 개인 채팅, 그룹, 채널(@채널이름 또는 -100… ID) 모두 된다.
- 받기: getUpdates 롱폴링으로 명령(/category, /recent …)과 분야 버튼 누름(callback_query)을 받는다.
  웹훅을 쓰지 않으므로 서버에 공인 주소·인증서가 필요 없다. 같은 토큰으로 getUpdates는 한 곳에서만 된다.
- 한도: 같은 채팅에 초당 1건, 그룹에는 분당 20건 정도. 넘으면 429와 retry_after를 준다.
- 그룹이 슈퍼그룹으로 바뀌면 400과 migrate_to_chat_id(새 ID)를 준다.

발송문은 프로젝트 지침 5장 형식(msg.render()) 그대로 보내고, 링크 미리보기는 끈다.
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

log = logging.getLogger("sokbo.telegram")

API = "https://api.telegram.org/bot{token}/{method}"
TEXT_MAX = 4096        # sendMessage text 최대 길이
RETRY_MAX_WAIT = 30    # 429일 때 기다릴 최대 초 (넘으면 이번 건은 실패로 둔다)
PREF_PREFIX = "tg:"    # room_prefs.json에서 카카오톡 방 키와 겹치지 않게 붙인다

COMMANDS = [
    {"command": "category", "description": "받을 분야 보기·고르기"},
    {"command": "exclude", "description": "받지 않을 키워드 보기·추가 (예: /exclude 손흥민)"},
    {"command": "include", "description": "뺀 키워드 다시 받기 (예: /include 손흥민)"},
    {"command": "recent", "description": "최근 속보 3건 다시 보기"},
    {"command": "help", "description": "도움말"},
]
HELP_TEXT = ("국내 언론사의 [속보]를 골라 이 채팅으로 바로 알려 드려요.\n\n"
             "/category 받을 분야 보기·고르기 (예: /category 정치 경제, /category 전체)\n"
             "/exclude 받지 않을 키워드 보기·추가 (예: /exclude 손흥민, 이스라엘)\n"
             "/include 뺀 키워드 다시 받기 (예: /include 손흥민, /include 전체)\n"
             "/recent 방금 보낸 속보 3건 다시 보기\n"
             "\"손흥민 소식은 이제 그만\"처럼 말로 해도 키워드를 빼 드려요.\n"
             "출처는 기사를 쓴 언론사, 시각은 기사 발행 시각이에요.")
PICK_HINT = "누르면 켜고 끌 수 있어요. [긴급]과 분야를 알 수 없는 속보는 항상 보내요."


class TelegramError(RuntimeError):
    def __init__(self, method: str, code: int, description: str, parameters: dict | None = None):
        super().__init__(f"텔레그램 API 실패 {method} ({code}): {description}")
        self.code = code
        self.description = description
        self.parameters = parameters or {}


class TelegramAPI:
    def __init__(self, token: str, sleep=time.sleep):
        self.token = token
        self.sleep = sleep

    def call(self, method: str, body: dict | None = None, timeout: float = 10) -> object:
        req = urllib.request.Request(API.format(token=self.token, method=method),
                                     data=json.dumps(body or {}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                r = json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                r = json.loads(e.read().decode("utf-8", "replace"))
            except ValueError:
                raise TelegramError(method, e.code, e.reason) from None
        if r.get("ok") is not True:
            raise TelegramError(method, r.get("error_code", 0), r.get("description", ""), r.get("parameters"))
        return r.get("result")

    def send_message(self, chat_id, text: str, reply_markup: dict | None = None) -> dict:
        body = {"chat_id": chat_id, "text": text[:TEXT_MAX], "disable_web_page_preview": True}
        if reply_markup:
            body["reply_markup"] = reply_markup
        try:
            return self.call("sendMessage", body)
        except TelegramError as e:
            wait = e.parameters.get("retry_after")
            if e.code == 429 and wait is not None and wait <= RETRY_MAX_WAIT:
                self.sleep(wait)
                return self.call("sendMessage", body)
            raise

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        return self.call("getUpdates", {"offset": offset, "timeout": timeout,
                                        "allowed_updates": ["message", "callback_query", "my_chat_member"]},
                         timeout=timeout + 10)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def edit_message(self, chat_id, message_id: int, text: str, reply_markup: dict | None = None) -> None:
        body = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if reply_markup:
            body["reply_markup"] = reply_markup
        self.call("editMessageText", body)

    def set_commands(self, commands: list[dict]) -> None:
        self.call("setMyCommands", {"commands": commands})


def parse_chat_ids(value: str | list | None) -> list[str]:
    if value is None:
        value = os.environ.get("TELEGRAM_CHAT_ID", "")
    if isinstance(value, str):
        value = value.split(",")
    return [str(v).strip() for v in value if str(v).strip()]


def category_keyboard(cats: list[str]) -> dict:
    """분야 버튼 (한 줄에 3개). 켜진 분야에 ✅. 아무것도 안 고르면 '전체'에 ✅."""
    on = set(cats)
    buttons = [{"text": ("✅ " if c in on else "") + c, "callback_data": f"cat:{c}"} for c in CATEGORIES]
    rows = [[{"text": ("✅ " if not on else "") + "전체", "callback_data": "cat:전체"}]]
    rows += [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    return {"inline_keyboard": rows}


def describe(cats: list[str]) -> str:
    return "전체" if not cats else ", ".join(cats)


def mute_keyboard(keywords: list[str]) -> dict | None:
    """뺀 키워드마다 누르면 다시 받는 버튼 (한 줄에 3개)."""
    if not keywords:
        return None
    buttons = [{"text": "❌ " + k, "callback_data": f"unmute:{i}"} for i, k in enumerate(keywords)]
    return {"inline_keyboard": [buttons[i:i + 3] for i in range(0, len(buttons), 3)]}


def mute_status(keywords: list[str]) -> str:
    if not keywords:
        return ("받지 않을 키워드가 없어요.\n"
                "/exclude 손흥민 처럼 넣거나 \"손흥민 소식 그만\"이라고 말하면 그 주제는 보내지 않아요.")
    return (f"받지 않는 키워드: {describe_mutes(keywords)}\n"
            "이 키워드가 들어간 속보와 같은 주제의 속보는 보내지 않아요. 누르면 다시 받아요.")


class TelegramSender:
    """TELEGRAM_CHAT_ID(쉼표로 여러 개)의 채팅마다 받을 분야에 맞는 속보를 보낸다."""

    def __init__(self, token: str | None = None, chat_id: str | list | None = None, api=None,
                 prefs: RoomPrefs | None = None, mute_filter: MuteFilter | None = None):
        token = token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_ids = parse_chat_ids(chat_id)
        if not token or not self.chat_ids:
            raise ValueError("TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 를 .env에 넣어 주세요")
        self.api = api or TelegramAPI(token)
        self.prefs = prefs
        self.mutes = MuteList(prefs)
        self.mute_filter = mute_filter or MuteFilter()
        self.recent: deque[Message] = deque(maxlen=3)

    @property
    def chat_id(self) -> str:  # 예전 코드·테스트 호환 (첫 번째 채팅)
        return self.chat_ids[0]

    def payload(self, msg: Message) -> dict:
        return {"chat_id": self.chat_id, "text": msg.render(), "disable_web_page_preview": True}

    def categories(self, chat_id: str) -> list[str]:
        saved = self.prefs.get(PREF_PREFIX + str(chat_id)) if self.prefs else None
        return saved if saved is not None else default_categories()

    def _send_one(self, chat_id: str, text: str) -> None:
        try:
            self.api.send_message(chat_id, text)
        except TelegramError as e:
            new_id = e.parameters.get("migrate_to_chat_id")
            if not new_id:
                raise
            # 그룹이 슈퍼그룹으로 바뀌었다: 이번 실행 동안은 새 ID로 보내고 .env 수정을 알린다
            new_id = str(new_id)
            log.warning("텔레그램 그룹 ID가 바뀌었습니다: .env의 TELEGRAM_CHAT_ID에서 %s 를 %s 로 바꿔 주세요",
                        chat_id, new_id)
            self.chat_ids = [new_id if c == chat_id else c for c in self.chat_ids]
            self.api.send_message(new_id, text)

    def send(self, msg: Message) -> None:
        text = msg.render()
        failed = sent = 0
        for cid in list(self.chat_ids):
            if not wanted(msg, self.categories(cid)):
                continue
            hit = self.mute_filter.blocked(msg.core, self.mutes.get(PREF_PREFIX + str(cid)))
            if hit:
                log.info("텔레그램 채팅 %s: 받지 않을 키워드 '%s'에 걸려 보내지 않음: %s", cid, hit, msg.core)
                continue
            try:
                self._send_one(cid, text)
                sent += 1
            except Exception as e:
                log.error("%s (채팅 %s)", e, cid)
                failed += 1
        if failed:
            raise RuntimeError(f"텔레그램: {failed}/{len(self.chat_ids)}개 채팅 전송 실패")
        if sent:
            self.recent.append(msg)


class Responder:
    """명령과 분야 버튼에 대한 답. 반환값은 (text, reply_markup) 또는 None."""

    def __init__(self, recent=lambda: [], prefs: RoomPrefs | None = None, chat_ids=lambda: [], llm=None):
        self.recent = recent
        self.prefs = prefs
        self.chat_ids = chat_ids
        self.mutes = MuteList(prefs)
        self.llm = llm

    def current(self, chat_id) -> list[str]:
        saved = self.prefs.get(PREF_PREFIX + str(chat_id)) if self.prefs else None
        return saved if saved is not None else default_categories()

    def choose(self, chat_id, arg: str) -> tuple[str, dict]:
        cats = self.current(chat_id)
        if arg.strip():
            picked = apply_choice(cats, arg)
            if picked is None:
                return "모르는 분야예요. 고를 수 있는 분야: " + ", ".join(CATEGORIES), category_keyboard(cats)
            cats = picked
            if self.prefs:
                self.prefs.set(PREF_PREFIX + str(chat_id), cats)
        return f"지금 받는 분야: {describe(cats)}\n{PICK_HINT}", category_keyboard(cats)

    def mute_view(self, chat_id) -> tuple[str, dict | None]:
        kws = self.mutes.get(PREF_PREFIX + str(chat_id))
        return mute_status(kws), mute_keyboard(kws)

    def mute(self, chat_id, keywords: list[str]) -> tuple[str, dict | None]:
        room = PREF_PREFIX + str(chat_id)
        if not keywords:
            return self.mute_view(chat_id)
        new = self.mutes.add(room, keywords)
        kws = self.mutes.get(room)
        if new:
            head = f"앞으로 '{', '.join(new)}' 관련 속보는 보내지 않을게요."
        else:
            head = f"'{', '.join(keywords)}'은(는) 이미 빼 두었어요."
        return f"{head}\n지금 받지 않는 키워드: {describe_mutes(kws)}\n다시 받으려면 아래 버튼을 누르거나 /include 키워드", \
            mute_keyboard(kws)

    def unmute(self, chat_id, keywords: list[str]) -> tuple[str, dict | None]:
        room = PREF_PREFIX + str(chat_id)
        if not keywords:
            return self.mute_view(chat_id)
        gone = self.mutes.remove(room, keywords)
        kws = self.mutes.get(room)
        head = (f"'{', '.join(gone)}' 관련 속보를 다시 보내 드릴게요." if gone
                else f"'{', '.join(keywords)}'은(는) 받지 않을 키워드에 없어요.")
        return f"{head}\n지금 받지 않는 키워드: {describe_mutes(kws)}", mute_keyboard(kws)

    def unmute_index(self, chat_id, index: int) -> tuple[str, dict | None]:
        kws = self.mutes.get(PREF_PREFIX + str(chat_id))
        if not 0 <= index < len(kws):
            return self.mute_view(chat_id)
        return self.unmute(chat_id, [kws[index]])

    def welcome(self, chat_id) -> str:
        if str(chat_id) in self.chat_ids():
            return "안녕하세요! 이 채팅으로 속보를 보내고 있어요.\n\n" + HELP_TEXT
        return ("안녕하세요! 이 채팅은 아직 받는 목록에 없어요.\n"
                f"서버의 .env 에 TELEGRAM_CHAT_ID={chat_id} 를 넣고 봇을 다시 시작하면 속보가 와요.\n"
                "(여러 곳이면 쉼표로 이어 씁니다)")

    def on_text(self, chat_id, text: str, free_text: bool = False) -> tuple[str, dict | None] | None:
        """free_text: 명령이 아닌 말도 키워드 제외 요청인지 살펴볼지 (1:1 채팅, 그룹에서 봇을 부른 말)."""
        text = text.strip()
        if not text:
            return None
        if text.startswith("/"):
            cmd, _, arg = text.partition(" ")
            cmd = cmd[1:].split("@", 1)[0].lower()   # /category@봇이름 형태도 받는다
        else:
            cmd, arg = "", text
        if cmd in ("category", "분야") or (not cmd and text.startswith("분야")):
            if not cmd:
                arg = text[2:]
            return self.choose(chat_id, arg)
        if cmd in ("include", "unmute") or (not cmd and re.match(r"제외\s*(해제|취소)", text)):
            if not cmd:
                arg = re.sub(r"^제외\s*(해제|취소)", "", text)
            return self.unmute(chat_id, parse_keywords(arg))
        if cmd in ("exclude", "mute") or (not cmd and re.match(r"제외(\s|$)", text)):
            if not cmd:
                arg = text[2:]
            if arg.strip() in ("목록", "보기", "리스트"):
                return self.mute_view(chat_id)
            return self.mute(chat_id, parse_keywords(arg))
        if cmd == "recent" or (not cmd and text.startswith("최근")):
            items = list(self.recent())[::-1][:3]
            if not items:
                return "아직 보낸 속보가 없어요. 새 속보가 나오면 바로 알려 드릴게요.", None
            return "\n\n".join(m.render() for m in items), None
        if cmd == "start":
            return self.welcome(chat_id), None
        if cmd == "help":
            return HELP_TEXT, None
        if not cmd and free_text:
            intent = parse_intent(text, self.llm)
            if intent:
                action, kws = intent
                return self.mute(chat_id, kws) if action == "add" else self.unmute(chat_id, kws)
        return None  # 그 밖의 대화에는 답하지 않는다 (그룹에서 시끄럽지 않게)


class UpdateListener:
    """getUpdates 롱폴링으로 명령·버튼을 받아 답한다. 끊기면 다시 시도한다 (최대 60초 간격)."""

    def __init__(self, api: TelegramAPI, responder: Responder):
        self.api = api
        self.responder = responder
        self.offset = 0
        self.username = ""   # 봇 사용자 이름 (그룹에서 @봇이름 으로 부른 말을 알아보는 데 씀)
        self.bot_id = None
        self._stop = threading.Event()

    def handle(self, u: dict) -> None:
        self.offset = max(self.offset, u.get("update_id", 0) + 1)
        if "callback_query" in u:
            q = u["callback_query"]
            m = q.get("message") or {}
            chat_id = (m.get("chat") or {}).get("id")
            data = q.get("data", "")
            if chat_id is None or not data.startswith(("cat:", "unmute:")):
                self.api.answer_callback(q["id"])
                return
            if data.startswith("unmute:"):
                try:
                    text, kb = self.responder.unmute_index(chat_id, int(data[7:]))
                except ValueError:
                    text, kb = self.responder.mute_view(chat_id)
            else:
                text, kb = self.responder.choose(chat_id, data[4:])
            self.api.answer_callback(q["id"], text.split("\n", 1)[0])
            try:
                self.api.edit_message(chat_id, m["message_id"], text, kb)
            except TelegramError as e:
                if "not modified" not in e.description:
                    raise
            return
        if "my_chat_member" in u:
            c = u["my_chat_member"]
            if c.get("new_chat_member", {}).get("status") in ("member", "administrator"):
                cid = c["chat"]["id"]
                log.info("텔레그램 봇이 채팅에 추가됨: %s (%s)", cid, c["chat"].get("title", ""))
                if c["chat"].get("type") != "channel":
                    self.api.send_message(cid, self.responder.welcome(cid))
            return
        m = u.get("message")
        if not m or "text" not in m:
            return
        cid = m["chat"]["id"]
        text = m["text"]
        free = m["chat"].get("type") == "private"
        if not free:  # 그룹에서는 @봇이름 으로 부르거나 봇 메시지에 답장한 말만 살펴본다
            mention = f"@{self.username}".lower() if self.username else ""
            if mention and mention in text.lower():
                text = re.sub(re.escape(mention), " ", text, flags=re.I).strip()
                free = not text.startswith("/")
            reply_from = ((m.get("reply_to_message") or {}).get("from") or {}).get("id")
            if self.bot_id is not None and reply_from == self.bot_id:
                free = True
        r = self.responder.on_text(cid, text, free_text=free)
        if r is None and m["chat"].get("type") == "private":
            r = (HELP_TEXT, None)  # 1:1 채팅에서는 모르는 말에 도움말로 답한다
        if r:
            self.api.send_message(cid, r[0], r[1])

    def poll_once(self) -> None:
        for u in self.api.get_updates(self.offset):
            try:
                self.handle(u)
            except Exception:
                log.exception("텔레그램 업데이트 처리 실패")
                self.offset = max(self.offset, u.get("update_id", 0) + 1)

    def run(self) -> None:
        try:
            self.api.set_commands(COMMANDS)
        except Exception as e:
            log.warning("텔레그램 명령 메뉴 등록 실패: %s", e)
        try:
            me = self.api.call("getMe")
            self.username, self.bot_id = me.get("username", ""), me.get("id")
        except Exception as e:
            log.warning("텔레그램 봇 정보(getMe) 받기 실패: %s", e)
        delay = 1
        while not self._stop.is_set():
            try:
                self.poll_once()
                delay = 1
            except TelegramError as e:
                if e.code == 409:
                    log.error("텔레그램 getUpdates 충돌: 같은 토큰으로 다른 곳(telegram_setup.py 등)이 실행 중이거나 "
                              "웹훅이 등록돼 있습니다")
                else:
                    log.warning("%s", e)
                delay = min(delay * 2, 60)
            except Exception as e:
                log.warning("텔레그램 업데이트 받기 실패: %s", e)
                delay = min(delay * 2, 60)
            if delay > 1:
                self._stop.wait(delay)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run, name="telegram-updates", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
