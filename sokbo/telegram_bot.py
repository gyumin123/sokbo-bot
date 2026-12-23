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
from datetime import datetime

from .category import CATEGORIES, RoomPrefs, apply_choice, default_categories, wanted
from . import delivery as dl
from . import summary as sm
from .mute import WATCH_KEY, WATCH_PROMPT, MuteFilter, MuteList, parse_intent, parse_keywords
from .mute import describe as describe_mutes
from .events import comparable, similarity
from .env import replace_chat_id
from .journal import AI_REASONS, REASONS
from .pipeline import Message

log = logging.getLogger("sokbo.telegram")

API = "https://api.telegram.org/bot{token}/{method}"
TEXT_MAX = 4096        # sendMessage text 최대 길이
RETRY_MAX_WAIT = 30    # 429일 때 기다릴 최대 초 (넘으면 이번 건은 실패로 둔다)
PREF_PREFIX = "tg:"    # room_prefs.json에서 카카오톡 방 키와 겹치지 않게 붙인다

COMMANDS = [
    {"command": "help", "description": "할 수 있는 일 모두 보기"},
    {"command": "start", "description": "이 채팅이 속보를 받는지 확인"},
    {"command": "category", "description": "받을 분야 보기·고르기"},
    {"command": "exclude", "description": "받지 않을 키워드 보기·추가 (예: /exclude 손흥민)"},
    {"command": "include", "description": "뺀 키워드 다시 받기 (예: /include 손흥민)"},
    {"command": "recent", "description": "최근 속보 3건 다시 보기"},
    {"command": "watch", "description": "꼭 받을 관심 키워드 (예: /watch 삼성전자)"},
    {"command": "quiet", "description": "방해 금지 시간 (예: /quiet 23-07)"},
    {"command": "summary", "description": "시간대를 정해 속보 요약 (예: /summary 9-18 18)"},
    {"command": "why", "description": "그 속보가 왜 안 왔는지 보기 (예: /why 손흥민)"},
    {"command": "feedback", "description": "모인 오판 신고 보기"},
]
HELP_TEXT = ("국내 언론사의 [속보]를 골라 이 채팅으로 바로 알려 드려요. 할 수 있는 일은 이래요.\n\n"
             "📌 확인\n"
             "/start 이 채팅이 속보를 받는 목록에 있는지 확인\n"
             "/recent 방금 보낸 속보 3건 다시 보기\n\n"
             "⚙️ 받을 속보 고르기\n"
             "/category 받을 분야 켜고 끄기 (예: /category 정치 경제, /category 전체)\n"
             "/exclude 받지 않을 키워드 보기·추가 (예: /exclude 손흥민, 이스라엘)\n"
             "/include 뺀 키워드 다시 받기 (예: /include 손흥민, /include 전체)\n"
             "/watch 꼭 받을 관심 키워드 (예: /watch 삼성전자). 분야를 꺼 두거나 제외 키워드와 겹쳐도 보내고 ⭐을 붙여요. "
             "/unwatch 삼성전자 로 풀어요.\n"
             "\"손흥민 소식은 이제 그만\", \"삼성전자 소식은 꼭 알려줘\"처럼 말로 해도 돼요.\n\n"
             "⏰ 시간 정하기\n"
             "/quiet 23-07 방해 금지 시간: 이때는 [긴급]만 바로 보내고 나머지는 끝나는 시각에 모아 보내요 (/quiet 끄기)\n"
             "/summary 9-18 → 그 시간대 속보를 지금 요약, /summary 9-18 18 → 매일 9시~18시 속보를 18시에 요약 "
             "(/summary 로 보기·끄기)\n"
             "\"매일 9시부터 18시까지 속보기사 18시에 요약해줘\"처럼 말해도 돼요.\n\n"
             "🔍 AI 판단 확인·바로잡기\n"
             "/why 키워드: 그 속보가 왜 안 왔는지 (같은 소식·새 사실 없음·분야·제외 키워드 등) 알려 드려요. "
             "\"손흥민 속보 왜 안 왔어?\"처럼 물어도 돼요.\n"
             "속보 아래 [🔁 이미 받은 소식이에요] 버튼: 중복으로 보낸 속보를 신고해요.\n"
             "/why 답의 [📮 놓친 속보로 신고] 버튼: 보냈어야 할 속보를 신고해요.\n"
             "/feedback 모인 신고 보기. 최근 신고는 AI가 같은 소식인지 판단할 때 예시로 참고해요.\n\n"
             "같은 사건은 AI가 하나로 묶고, 새 사실이 있을 때만 [후속]으로 보내요. "
             "출처는 기사를 쓴 언론사, 시각은 기사 발행 시각이에요.\n"
             "그룹에서는 /recent@봇이름 처럼 명령 뒤에 봇 이름을 붙여 주세요. 말로 하려면 봇이 그룹 관리자여야 해요 "
             "(아니면 봇 메시지에 답장으로 말해 주세요).")
# "너는 뭘 할 수 있어?", "기능 알려줘" 같은 말 → 도움말
HELP_RE = re.compile(
    r"(뭘|뭐|무엇|어떤\s*것|어떤\s*걸|어떤걸|무슨\s*일)\S*\s*(을|를)?\s*(할|해\s*줄|해줄)\s*수"
    r"|할\s*수\s*있는\s*(게|것|거|일|기능)"
    r"|(기능|명령어?|사용법|쓰는\s*법)\s*(을|를|이|가|좀)?\s*(알려|보여|뭐|목록|설명|있)"
    r"|^\s*(도움말|사용법|명령어|기능|help|도와줘)\s*\??\s*$", re.I)
# "손흥민 속보 왜 안 왔어?", "왜 손흥민 소식은 안 와?" → /why 손흥민
_WHY_TAIL = r"\s*(?:속보|소식|기사|뉴스)?\s*(?:는|은|이|가|도)?\s*"
WHY_RE = [re.compile(r"^(?P<kw>.+?)" + _WHY_TAIL + r"왜\s*(?:안|못)\s*(?:왔|와|오|보냈|보내|받|떴|떠)"),
          re.compile(r"^왜\s*(?P<kw>.+?)" + _WHY_TAIL + r"(?:안|못)\s*(?:왔|와|오|보냈|보내|받|떴|떠)")]
RECENT_RE = re.compile(r"(최근|방금|아까|오늘|지금까지|마지막).{0,8}(속보|기사|소식|뉴스|보낸\s*거)"
                       r".{0,6}(보여|알려|뭐|줘|있어|있나|왔)"
                       r"|(속보|기사|소식|뉴스).{0,4}(다시|또)\s*(보여|알려)")
# 그룹에서 봇을 부르는 말 ("속보봇", "봇아", "봇,")
CALL_RE = re.compile(r"^\s*(속보\s*봇|봇)\s*(아|야|님)?\s*[,!?~.]?\s+")
ROUTE_ACTIONS = ("start", "help", "recent", "category", "exclude", "include", "watch", "unwatch",
                 "why", "quiet", "summary", "feedback")
ROUTE_PROMPT = (
    "텔레그램 속보 알림 봇에게 사용자가 명령어 없이 한 말이 주어진다. 어떤 기능을 원하는지 골라라.\n"
    "- recent: 최근에 보낸 속보를 다시 보고 싶다 (예: '최근 기사 보여줘', '아까 뭐 왔어?')\n"
    "- help: 봇이 뭘 할 수 있는지, 사용법\n"
    "- start: 이 채팅이 속보를 받는지 확인\n"
    "- category: 받을 분야 보기·바꾸기. arg에 분야 이름(정치, 경제, 사회, 국제, 북한, 재난·사고, IT·과학, "
    "문화·연예, 스포츠, 전체) 또는 빈 값\n"
    "- exclude: 특정 주제 속보를 받지 않겠다. arg에 키워드 (예: '손흥민 소식 그만' → 손흥민)\n"
    "- include: 뺀 주제를 다시 받겠다. arg에 키워드\n"
    "- watch: 특정 주제 속보는 꼭 받겠다. arg에 키워드 (예: '삼성전자 소식은 꼭 알려줘')\n"
    "- unwatch: 꼭 받기로 한 주제를 풀겠다. arg에 키워드\n"
    "- why: 어떤 속보가 왜 안 왔는지 묻는다. arg에 키워드\n"
    "- quiet: 방해 금지 시간 정하기·끄기. arg는 '23-07' 같은 시각 범위, '끄기' 또는 빈 값\n"
    "- summary: 속보 요약. 24시간제로 arg를 쓴다. '9-18 19'(매일 9시~18시 속보를 19시에 요약), "
    "'9-18'(그 시간대를 지금 요약), '3시간'(최근 3시간을 지금 요약), '8 20'(매일 그 시각에 지난 12시간 요약), "
    "'지금', '끄기' 또는 빈 값(설정 보기)\n"
    "- feedback: 모인 오판 신고 보기\n"
    "- none: 그 밖의 말 (잡담, 봇과 상관없는 말)\n"
    "여러 키워드를 늘어놓으면 모두 arg에 쉼표로 넣는다 (예: 'ai, 삼성전자, 손흥민 관심키워드로' → watch, 'ai, 삼성전자, 손흥민'). "
    "키워드는 기사 제목에 그대로 나올 짧은 명사만 쓰고 '소식', '뉴스', '속보' 같은 말은 빼라. "
    "여러 개면 쉼표로 잇는다.\n"
    '반드시 JSON 한 줄로만 답하라: {"action": "recent", "arg": ""}'
)
FEEDBACK_BUTTON = "🔁 이미 받은 소식이에요"
WHY_HOURS = 24
PICK_HINT = "누르면 켜고 끌 수 있어요. [긴급]과 분야를 알 수 없는 속보는 항상 보내요."


class HTML(str):
    """텔레그램 HTML 서식으로 보낼 글 (요약의 제목 링크 등)."""


class TelegramError(RuntimeError):
    def __init__(self, method: str, code: int, description: str, parameters: dict | None = None):
        super().__init__(f"텔레그램 API 실패 {method} ({code}): {description}")
        self.code = code
        self.description = description
        self.parameters = parameters or {}


def retriable(e: Exception) -> bool:
    """잠시 뒤 다시 보내면 될 수 있는 실패인지. 네트워크 오류·시간 초과·텔레그램 서버 오류·429는 다시 보내고,
    봇 차단(403)·없는 채팅(400)·토큰 오류(401) 같은 것은 다시 보내도 안 되므로 보내지 않는다."""
    if isinstance(e, TelegramError):
        return e.code == 429 or e.code >= 500 or e.code == 0
    return isinstance(e, (OSError, TimeoutError, ValueError))  # URLError·연결 끊김·응답이 JSON이 아님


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

    def send_message(self, chat_id, text: str, reply_markup: dict | None = None, reply_to: int | None = None) -> dict:
        body = {"chat_id": chat_id, "text": text[:TEXT_MAX], "disable_web_page_preview": True}
        if isinstance(text, HTML):
            body["parse_mode"] = "HTML"
        if reply_to:  # 어떤 말에 대한 답인지 보이게 (원래 말이 지워졌어도 보내지게 한다)
            body["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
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

    def edit_markup(self, chat_id, message_id: int, reply_markup: dict | None) -> None:
        self.call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id,
                                             "reply_markup": reply_markup or {"inline_keyboard": []}})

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


def feedback_keyboard(msg: Message) -> dict | None:
    """속보 아래 오판 신고 버튼 (TELEGRAM_FEEDBACK_BUTTONS=0 이면 달지 않는다)."""
    if not msg.event_id or os.environ.get("TELEGRAM_FEEDBACK_BUTTONS", "1") == "0":
        return None
    return {"inline_keyboard": [[{"text": FEEDBACK_BUTTON, "callback_data": f"fb:dup:{msg.event_id}"}]]}


def _hm(dt) -> str:
    return dt.astimezone(dl.KST).strftime("%H:%M") if dt else "--:--"


def watch_keyboard(keywords: list[str]) -> dict | None:
    if not keywords:
        return None
    buttons = [{"text": "❌ " + k, "callback_data": f"unwatch:{i}"} for i, k in enumerate(keywords)]
    return {"inline_keyboard": [buttons[i:i + 3] for i in range(0, len(buttons), 3)]}


def watch_status(keywords: list[str]) -> str:
    if not keywords:
        return ("관심 키워드가 없어요.\n"
                "/watch 삼성전자 처럼 넣거나 \"삼성전자 소식은 꼭 알려줘\"라고 말하면 분야 설정과 상관없이 보내요.")
    return (f"관심 키워드: {describe_mutes(keywords)}\n"
            "이 주제의 속보는 분야를 꺼 두거나 제외 키워드와 겹쳐도 ⭐을 붙여 보내요. 누르면 풀어요.")


def read_outbox(path, limit: int = 3) -> list[str]:
    """outbox.log(모든 채널 공통 발송 기록)의 마지막 속보들, 최근 것부터."""
    try:
        with open(path, encoding="utf-8") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 20000))
            tail = f.read()
    except OSError:
        return []
    blocks = re.split(r"^=== .*$", tail, flags=re.M)[1:]
    return [b.strip() for b in blocks if b.strip()][::-1][:limit]


def mute_status(keywords: list[str]) -> str:
    if not keywords:
        return ("받지 않을 키워드가 없어요.\n"
                "/exclude 손흥민 처럼 넣거나 \"손흥민 소식 그만\"이라고 말하면 그 주제는 보내지 않아요.")
    return (f"받지 않는 키워드: {describe_mutes(keywords)}\n"
            "이 키워드가 들어간 속보와 같은 주제의 속보는 보내지 않아요. 누르면 다시 받아요.")


class TelegramSender:
    """TELEGRAM_CHAT_ID(쉼표로 여러 개)의 채팅마다 받을 분야에 맞는 속보를 보낸다."""

    def __init__(self, token: str | None = None, chat_id: str | list | None = None, api=None,
                 prefs: RoomPrefs | None = None, mute_filter: MuteFilter | None = None, journal=None,
                 delivery=None):
        token = token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_ids = parse_chat_ids(chat_id)
        if not token or not self.chat_ids:
            raise ValueError("TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 를 .env에 넣어 주세요")
        self.api = api or TelegramAPI(token)
        self.prefs = prefs
        self.mutes = MuteList(prefs)
        self.mute_filter = mute_filter or MuteFilter()
        self.watches = MuteList(prefs, WATCH_KEY)
        self.watch_filter = MuteFilter(self.mute_filter.llm, WATCH_PROMPT)
        self.recent: deque[Message] = deque(maxlen=3)
        self.journal = journal    # 선택: 채팅마다 보냈는지·왜 걸렀는지 기록 (/why, 요약)
        self.delivery = delivery  # 선택: 방해 금지 대기열·요약 기록 (sokbo.delivery.Delivery)
        self.outbox = None        # 선택: outbox.log 경로 (업데이트 전 발송분을 요약에 채울 때)
        self.env_path = None      # 선택: .env 경로 (그룹 ID가 바뀌면 TELEGRAM_CHAT_ID를 고칠 때)
        self._migrate_lock = threading.Lock()  # 발송 스레드와 답장 스레드가 함께 부른다

    @property
    def chat_id(self) -> str:  # 예전 코드·테스트 호환 (첫 번째 채팅)
        return self.chat_ids[0]

    def payload(self, msg: Message) -> dict:
        return {"chat_id": self.chat_id, "text": msg.render(), "disable_web_page_preview": True}

    def categories(self, chat_id: str) -> list[str]:
        saved = self.prefs.get(PREF_PREFIX + str(chat_id)) if self.prefs else None
        return saved if saved is not None else default_categories()

    def pref(self, key: str, chat_id):
        return self.prefs.get(key + PREF_PREFIX + str(chat_id)) if self.prefs else None

    def summary_items(self, chat_id) -> list:
        saved = self.pref(dl.DIGEST_KEY, chat_id)
        return saved if saved is not None else dl.default_digest_hours()

    def _note(self, chat_id, msg: Message, verdict: str, reason: str, detail: str = "") -> None:
        if self.journal is not None:
            self.journal.record(title=msg.core, core=msg.core, source=msg.source, link=msg.link,
                                published=msg.published, verdict=verdict, reason=reason, detail=detail,
                                event_id=msg.event_id, chat_id=str(chat_id))

    def migrate(self, old, new) -> bool:
        """그룹이 슈퍼그룹으로 바뀌어 ID가 달라지면 받는 목록·.env·설정·기록을 새 ID로 옮긴다."""
        old, new = str(old), str(new)
        with self._migrate_lock:
            if old not in self.chat_ids or old == new:  # 등록한 적 없는 그룹이거나 이미 옮김
                return False
            self.chat_ids = list(dict.fromkeys(new if c == old else c for c in self.chat_ids))
            log.info("텔레그램 그룹 ID가 바뀌어 새 ID로 옮깁니다: %s → %s", old, new)
            steps = [("설정", lambda: self.prefs and self.prefs.move(PREF_PREFIX + old, PREF_PREFIX + new)),
                     ("발송 기록", lambda: self.journal and self.journal.move_chat(old, new)),
                     ("대기열", lambda: self.delivery and self.delivery.move_chat(old, new)),
                     (".env", lambda: self.env_path and replace_chat_id(self.env_path, old, new))]
            for name, step in steps:  # 하나가 실패해도 나머지는 옮기고, 속보는 새 ID로 계속 보낸다
                try:
                    step()
                except Exception as e:
                    log.error("그룹 ID 옮기기 실패 (%s): %s. TELEGRAM_CHAT_ID의 %s 를 %s 로 직접 바꿔 주세요",
                              name, e, old, new)
            return True

    def _send_one(self, chat_id: str, text: str, markup: dict | None = None) -> str:
        """보내고, 실제로 보낸 채팅 ID를 돌려준다 (그룹 ID가 바뀌었으면 새 ID)."""
        try:
            self.api.send_message(chat_id, text, markup)
            return chat_id
        except TelegramError as e:
            new_id = e.parameters.get("migrate_to_chat_id")
            if not new_id:
                raise
            self.migrate(chat_id, new_id)
            self.api.send_message(str(new_id), text, markup)
            return str(new_id)

    def send(self, msg: Message) -> None:
        text = msg.render()
        markup = feedback_keyboard(msg)
        failed = sent = 0
        for cid in list(self.chat_ids):
            room = PREF_PREFIX + str(cid)
            watched = self.watch_filter.blocked(msg.core, self.watches.get(room))  # 관심 키워드는 분야·제외보다 우선
            if not watched:
                if not wanted(msg, self.categories(cid)):
                    self._note(cid, msg, "skip", "category", msg.category)
                    continue
                hit = self.mute_filter.blocked(msg.core, self.mutes.get(room))
                if hit:
                    log.info("텔레그램 채팅 %s: 받지 않을 키워드 '%s'에 걸려 보내지 않음: %s", cid, hit, msg.core)
                    self._note(cid, msg, "skip", "muted", hit)
                    continue
            star = "⭐ " if watched else ""
            detail = msg.label + (f" 관심 {watched}" if watched else "")
            if (self.delivery is not None and msg.label != "[긴급]"
                    and dl.in_quiet(self.pref(dl.QUIET_KEY, cid))):
                self.delivery.queue(cid, star + dl.queue_line(msg))
                self._note(cid, msg, "sent", "sent", detail + " 방해 금지로 모아 보냄")
                sent += 1
                continue
            try:
                cid = self._send_one(cid, star + text, markup)
                sent += 1
                self._note(cid, msg, "sent", "sent", detail)
            except Exception as e:
                if self.delivery is not None and retriable(e):
                    # 잠깐 끊긴 것일 수 있으니 대기열에 두고 다음 주기부터 다시 보낸다 (tick)
                    log.warning("%s (채팅 %s): 잠시 뒤 다시 보냅니다", e, cid)
                    self.delivery.add_retry(cid, star + text, markup, self._note_fields(msg, detail))
                    self._note(cid, msg, "skip", "failed", "잠시 뒤 다시 보냄: " + str(e)[:80])
                    continue
                log.error("%s (채팅 %s)", e, cid)
                failed += 1
                self._note(cid, msg, "skip", "failed", str(e)[:100])
        if failed:
            raise RuntimeError(f"텔레그램: {failed}/{len(self.chat_ids)}개 채팅 전송 실패")
        if sent:
            self.recent.append(msg)

    @staticmethod
    def _note_fields(msg: Message, detail: str) -> dict:
        return dict(title=msg.core, core=msg.core, source=msg.source, link=msg.link,
                    published=msg.published.isoformat() if msg.published else None,
                    detail=detail, event_id=msg.event_id)

    def retry_failed(self, now: float | None = None) -> None:
        """대기열에 둔 실패한 속보를 다시 보낸다. 또 실패하면 간격을 늘려 다음에 다시."""
        for r in self.delivery.due_retries(now):
            cid = r["chat_id"]
            if cid not in self.chat_ids:  # 받는 목록에서 빠진 채팅
                self.delivery.retry_done(r["id"])
                continue
            try:
                cid = self._send_one(cid, r["text"], r["markup"])
            except Exception as e:
                if retriable(e):
                    log.warning("재전송 실패 %d번째 (채팅 %s): %s", r["attempts"], cid, e)
                    self.delivery.retry_later(r["id"], r["attempts"], now)
                else:
                    log.error("재전송 포기 (채팅 %s): %s", cid, e)
                    self.delivery.retry_done(r["id"])
                continue
            self.delivery.retry_done(r["id"])
            log.info("재전송 성공 (채팅 %s, %d번째): %s", cid, r["attempts"], r["text"].split("\n", 1)[0][:60])
            n = r["note"] or {}
            if self.journal is not None and n:
                self.journal.record(title=n.get("title", ""), core=n.get("core", ""), source=n.get("source", ""),
                                    link=n.get("link", ""),
                                    published=datetime.fromisoformat(n["published"]) if n.get("published") else None,
                                    verdict="sent", reason="sent", detail=(n.get("detail") or "") + " 재전송",
                                    event_id=n.get("event_id", 0), chat_id=cid)


    def tick(self, now: datetime | None = None) -> None:
        """수집 주기마다 부른다: 방해 금지가 끝난 채팅에 모아 둔 속보를 보내고, 요약 시각이면 요약을 보낸다."""
        if self.delivery is None:
            return
        self.retry_failed()
        now = dl.kst(now)
        for cid in self.delivery.queued_chats():
            if cid not in self.chat_ids or dl.in_quiet(self.pref(dl.QUIET_KEY, cid), now):
                continue
            rows = self.delivery.peek(cid)
            if rows:
                head = f"🌙 방해 금지 시간 동안 온 속보 {len(rows)}건이에요."
                for part, last_id in dl.chunk_rows(head, rows):
                    if not self._try_send(cid, part):
                        break  # 못 보낸 것부터는 대기열에 남겨 다음 주기에 다시 보낸다
                    self.delivery.drop_upto(cid, last_id)
        if self.journal is None:
            return
        for cid in list(self.chat_ids):
            for item in self.summary_items(cid):
                at = sm.due(item, now)
                if at is None or not self.delivery.mark_digest(cid, sm.slot(item, at)):
                    continue
                span = None if isinstance(item, int) else sm.window(item, at)
                text = dl.build_digest(self.journal, cid, now, outbox=self.outbox, llm=self.mute_filter.llm, span=span)
                if not text and span:  # 직접 등록한 시간대는 속보가 없었다는 것도 알려 준다
                    text = f"🗞 <b>속보 요약</b> ({dl.describe_span(*span)})\n이 시간대에 보낸 속보가 없어요."
                if text:
                    for part in dl.chunk_lines(text):
                        self._try_send(cid, HTML(part))

    def _try_send(self, cid, text: str) -> bool:
        try:
            self._send_one(cid, text)
            return True
        except Exception as e:
            log.error("%s (채팅 %s)", e, cid)
            return False


class Responder:
    """명령과 분야 버튼에 대한 답. 반환값은 (text, reply_markup) 또는 None."""

    def __init__(self, recent=lambda: [], prefs: RoomPrefs | None = None, chat_ids=lambda: [], llm=None,
                 journal=None, outbox=None):
        self.recent = recent
        self.journal = journal
        self.outbox = outbox   # 선택: outbox.log 경로. 판단 기록이 생기기 전(업데이트 전)에 보낸 속보를 찾을 때 씀
        self.watches = MuteList(prefs, WATCH_KEY)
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

    def recent_view(self, chat_id) -> str:
        items = self.journal.recent_rendered(chat_id) if self.journal is not None else []
        if not items:  # 판단 기록이 없으면(예전 버전) 메모리에 있는 것
            items = [m.render() for m in list(self.recent())[::-1][:3]]
        if not items and self.outbox:
            items = read_outbox(self.outbox)
            if items:
                return "\n\n".join(items) + "\n\n(업데이트 전 발송 기록이라 이 채팅의 분야·제외 설정과 다를 수 있어요)"
        if not items:
            return "아직 이 채팅으로 보낸 속보가 없어요. 새 속보가 나오면 바로 알려 드릴게요."
        return "\n\n".join(items)

    def route(self, text: str, use_llm: bool = True) -> tuple[str, str] | None:
        """명령어 없이 한 말 → (명령, 인자). 분명한 말은 규칙으로, 나머지는 AI에게 묻는다.
        키워드 제외·관심처럼 규칙으로 못 잡은 말은 None (on_text가 이어서 살핀다)."""
        for r in WHY_RE:
            m = r.match(text)
            if m:
                return "why", m.group("kw")
        if HELP_RE.search(text):
            return "help", ""
        if "요약" in text and not re.search(r"방해\s*금지", text):
            # 그룹에서 봇을 부르지 않은 말이면 속보 요약 이야기가 분명할 때만 답한다 ("회의록 요약해줘"는 넘김)
            if use_llm or (re.search(r"속보|기사|뉴스|소식|^\s*(요약|지금|매일)", text)
                           and sm.parse(text).kind != "error"):
                return "summary", text
            return "none", ""  # 뒤의 키워드 규칙("… 그만")에도 걸리지 않게
        if RECENT_RE.search(text):
            return "recent", ""
        if re.search(r"방해\s*금지", text):
            if re.search(r"(끄|꺼|해제|풀|취소|없애)", text):
                return "quiet", "끄기"
            nums = re.findall(r"\d{1,2}", text)
            return "quiet", "-".join(nums[:2]) if len(nums) >= 2 else ""
        if re.search(r"신고.{0,6}(목록|모아|보여|현황|몇)", text):
            return "feedback", ""
        if self.llm is not None and use_llm:
            return self._llm_route(text)
        return None

    def _llm_route(self, text: str) -> tuple[str, str] | None:
        out = self.llm.chat(ROUTE_PROMPT, f"사용자의 말: {text[:300]}", max_tokens=300)
        if not out:
            return None
        try:
            d = json.loads(out[out.index("{"):out.rindex("}") + 1])
        except (ValueError, json.JSONDecodeError):
            log.warning("LLM 명령 해석 실패: %r", out[:80])
            return None
        action, arg = str(d.get("action") or "none"), str(d.get("arg") or "").strip()[:100]
        if action not in ROUTE_ACTIONS:
            return None
        if action in ("exclude", "include", "watch", "unwatch", "why") and not arg:
            return None
        return action, arg

    # ---- 관심 키워드 -----------------------------------------------------------
    def watch_view(self, chat_id) -> tuple[str, dict | None]:
        kws = self.watches.get(PREF_PREFIX + str(chat_id))
        return watch_status(kws), watch_keyboard(kws)

    def watch(self, chat_id, keywords: list[str]) -> tuple[str, dict | None]:
        room = PREF_PREFIX + str(chat_id)
        if not keywords:
            return self.watch_view(chat_id)
        new = self.watches.add(room, keywords)
        kws = self.watches.get(room)
        head = (f"앞으로 '{', '.join(new)}' 관련 속보는 분야·제외 설정과 상관없이 ⭐을 붙여 꼭 보낼게요." if new
                else f"'{', '.join(keywords)}'은(는) 이미 관심 키워드예요.")
        return f"{head}\n관심 키워드: {describe_mutes(kws)}\n풀려면 아래 버튼을 누르거나 /unwatch 키워드", watch_keyboard(kws)

    def unwatch(self, chat_id, keywords: list[str]) -> tuple[str, dict | None]:
        room = PREF_PREFIX + str(chat_id)
        if not keywords:
            return self.watch_view(chat_id)
        gone = self.watches.remove(room, keywords)
        kws = self.watches.get(room)
        head = (f"'{', '.join(gone)}'을(를) 관심 키워드에서 뺐어요. 이제 분야·제외 설정대로 보내요." if gone
                else f"'{', '.join(keywords)}'은(는) 관심 키워드에 없어요.")
        return f"{head}\n관심 키워드: {describe_mutes(kws)}", watch_keyboard(kws)

    def unwatch_index(self, chat_id, index: int) -> tuple[str, dict | None]:
        kws = self.watches.get(PREF_PREFIX + str(chat_id))
        if not 0 <= index < len(kws):
            return self.watch_view(chat_id)
        return self.unwatch(chat_id, [kws[index]])

    # ---- 방해 금지·요약 ---------------------------------------------------------
    def quiet(self, chat_id, arg: str) -> tuple[str, None]:
        key = dl.QUIET_KEY + PREF_PREFIX + str(chat_id)
        cur = self.prefs.get(key) if self.prefs else None
        if not arg.strip():
            return dl.describe_quiet(cur), None
        v = dl.parse_quiet(arg)
        if v is None:
            return "시간을 '시작-끝'으로 알려 주세요. 예: /quiet 23-07 (밤 11시~아침 7시), 끄기: /quiet 끄기", None
        if self.prefs:
            self.prefs.set(key, None if v == "off" else list(v))
        if v == "off":
            return "방해 금지 시간을 껐어요. 이제 속보를 바로 보내요.", None
        return dl.describe_quiet(list(v)), None

    def _summary_items(self, chat_id) -> list:
        saved = self.prefs.get(dl.DIGEST_KEY + PREF_PREFIX + str(chat_id)) if self.prefs else None
        return saved if saved is not None else dl.default_digest_hours()

    def _save_summary(self, chat_id, items: list) -> list:
        items = sm.sort_items(items)
        if self.prefs:
            self.prefs.set(dl.DIGEST_KEY + PREF_PREFIX + str(chat_id), items)
        return items

    def summary(self, chat_id, arg: str) -> tuple[str, dict | None]:
        req = sm.parse(arg)
        items = self._summary_items(chat_id)
        if req.kind == "error":
            return f"{req.note}\n{sm.USAGE}", None
        if req.kind == "show":
            return sm.describe(items), sm.keyboard(items)
        if req.kind == "now":
            return self.summary_now(chat_id, req), None
        if req.kind == "off":
            return self.summary_off(chat_id, req, items)
        new = sm.make_items(req)
        if req.kind == "times":  # '8 20'은 지난 12시간 요약의 시각을 통째로 바꾸고, 시간대 요약은 그대로 둔다
            kept = [it for it in items if not isinstance(it, int)]
        else:
            kept = items
        merged = sm.sort_items(kept + new)
        if len(merged) > sm.ITEM_MAX:
            return f"요약은 {sm.ITEM_MAX}개까지 등록할 수 있어요. 안 쓰는 것을 먼저 꺼 주세요.", sm.keyboard(items)
        items = self._save_summary(chat_id, merged)
        lines = ["요약을 등록했어요."] + ["✅ " + sm.describe_item(it) for it in new]
        if req.note:
            lines.append(req.note)
        others = [it for it in items if it not in new]
        if others:
            lines += ["", "함께 받는 요약"] + ["• " + sm.describe_item(it) for it in others]
        lines += ["", "필요 없는 요약은 아래 버튼으로 꺼요."]
        return "\n".join(lines), sm.keyboard(items)

    def summary_now(self, chat_id, req) -> str:
        if self.journal is None:
            return "판단 기록이 꺼져 있어 요약을 만들 수 없어요."
        now = dl.kst()
        span = sm.now_window(*req.ranges[0], now, req.yesterday) if req.ranges else None
        text = dl.build_digest(self.journal, chat_id, now, req.hours, outbox=self.outbox, llm=self.llm,
                               on_demand=True, span=span)
        if text:
            return HTML(text)
        when = dl.describe_span(*span) if span else f"지난 {req.hours:g}시간"
        return f"{when} 동안 이 채팅으로 보낸 속보가 없어요."

    def summary_off(self, chat_id, req, items: list) -> tuple[str, dict | None]:
        if req.ranges:
            gone = [it for it in items if not isinstance(it, int)
                    and any(it[:2] == [a, b] and at in (None, it[2]) for a, b, at in req.ranges)]
        elif req.times:
            gone = [it for it in items if sm.send_minute(it) in req.times]
        else:
            gone = items
        if (req.ranges or req.times) and not gone:
            return "그 시각에 등록된 요약이 없어요.\n" + sm.describe(items), sm.keyboard(items)
        items = self._save_summary(chat_id, [it for it in items if it not in gone])
        if not items:
            return "속보 요약을 모두 껐어요. 이제 요약은 꺼져 있어요.\n다시 받으려면 /summary 9-18 18 처럼 적어 주세요.", None
        return "\n".join(["요약을 껐어요."] + ["❌ " + sm.describe_item(it) for it in gone]
                         + ["", "계속 받는 요약"] + ["• " + sm.describe_item(it) for it in items]), sm.keyboard(items)

    def summary_remove(self, chat_id, key: str) -> tuple[str, dict | None]:
        """요약 끄기 버튼. 이미 꺼진 요약이면 지금 설정을 보여 준다."""
        items = self._summary_items(chat_id)
        if key in [sm.item_key(it) for it in items]:
            items = self._save_summary(chat_id, [it for it in items if sm.item_key(it) != key])
        return sm.describe(items), sm.keyboard(items)

    # ---- /why: 왜 안 왔는지 -------------------------------------------------
    def why(self, chat_id, keyword: str) -> tuple[str, dict | None]:
        keyword = " ".join(parse_keywords(keyword)) or keyword.strip()
        if not keyword:
            return ("어떤 속보가 궁금한지 키워드를 붙여 주세요. 예: /why 손흥민\n"
                    "최근 24시간 동안 그 말이 제목에 든 기사를 왜 보냈는지, 왜 안 보냈는지 알려 드려요."), None
        if self.journal is None:
            return "판단 기록이 꺼져 있어 확인할 수 없어요.", None
        found, unjudged = self.journal.search(keyword, chat_id, hours=WHY_HOURS)
        if not found and not unjudged:
            return (f"최근 {WHY_HOURS}시간 동안 모은 기사 중 제목에 '{keyword}'이(가) 들어간 기사가 없어요.\n"
                    "봇이 보는 언론사 피드에 아직 안 올라왔거나 제목에 다른 말이 쓰였을 수 있어요. "
                    "더 짧은 키워드로 다시 물어봐 주세요."), None
        lines = [f"제목에 '{keyword}'이(가) 든 최근 기사예요."]
        buttons = []
        for i, (d, mine) in enumerate(found, 1):
            lines.append(f"\n{i}. {d.title} ({d.source} {_hm(d.published)})")
            target = d
            if d.verdict == "sent" or d.reason == "grouped":
                if mine is None:
                    lines.append(f"→ {d.explain()}. 다만 이 채팅으로 보낸 기록은 없어요 (받는 목록에 없었거나 봇 업데이트 전).")
                    continue
                if mine.verdict == "sent":
                    lines.append(f"→ {d.explain() if d.reason == 'grouped' else '이 채팅으로 보냈어요'} "
                                 f"({_hm(mine.at)})")
                    continue
                target = mine
            lines.append(f"→ 안 보냄: {target.explain()}")
            if target.reason in AI_REASONS or target.reason == "category":
                buttons.append({"text": f"📮 {i}번 놓친 속보로 신고", "callback_data": f"fb:miss:{target.id}"})
        for title, source, _link, _published in unjudged:
            lines.append(f"\n· {title} ({source})\n→ 안 보냄: {REASONS['startup']}")
        if buttons:
            lines.append("\n판단이 틀렸으면 아래 버튼으로 알려 주세요. 다음 AI 판단에 예시로 들어가요.")
        kb = {"inline_keyboard": [buttons[i:i + 2] for i in range(0, len(buttons), 2)]} if buttons else None
        return "\n".join(lines), kb

    # ---- 오판 신고 -----------------------------------------------------------
    def report_duplicate(self, chat_id, user: dict, event_id: int, message_text: str) -> str:
        if self.journal is None:
            return "신고 기록이 꺼져 있어요."
        first = (message_text or "").split("\n", 1)[0].strip().removeprefix("⭐").strip()  # ⭐: 관심 키워드 표시
        m = re.match(r"^\[([^\]]+)\]\s*(.*)$", first)
        label, core = (m.group(1), m.group(2)) if m else ("", first)
        if label == "후속":
            cores = self.journal.event_cores(event_id)
            compared = cores[:cores.index(core)] if core in cores else [c for c in cores if c != core]
            reason = "followup"
        else:
            # 신고를 늦게 눌러도 그 속보를 받기 전 6시간에서 찾고, 비슷한 것이 없으면 짝을 비워 둔다
            sent = self.journal.recent_sent(chat_id, before=self.journal.sent_at(chat_id, event_id, core),
                                            exclude_event=event_id)
            compared = sorted((t for t in sent if comparable(t, core)), key=lambda t: similarity(t, core),
                              reverse=True)[:1]
            reason = "correction" if label == "정정" else "breaking"
        ok = self.journal.add_feedback(chat_id=chat_id, user_id=user.get("id", ""), kind="duplicate",
                                       user_name=user.get("first_name", "") or user.get("username", ""),
                                       reason=reason, core=core, compared=compared)
        if not ok:
            return "이미 신고한 속보예요."
        if not compared:
            return "중복으로 신고했어요. 어떤 속보와 겹치는지는 찾지 못해 기록만 해 둘게요."
        return "중복으로 신고했어요. 비슷한 소식은 AI가 참고해 거를게요."

    def report_missed(self, chat_id, user: dict, decision_id: int) -> str:
        if self.journal is None:
            return "신고 기록이 꺼져 있어요."
        d = self.journal.get(decision_id)
        if d is None:
            return "기록이 오래돼 찾지 못했어요."
        compared = self.journal.event_cores(d.event_id) if d.reason in AI_REASONS else []
        ok = self.journal.add_feedback(chat_id=chat_id, user_id=user.get("id", ""), kind="missed",
                                       user_name=user.get("first_name", "") or user.get("username", ""),
                                       reason=d.reason, core=d.core or d.title, compared=compared)
        if not ok:
            return "이미 신고한 속보예요."
        if d.reason == "category":
            return "놓친 속보로 신고했어요. 분야 분류가 틀렸는지 모아 볼게요."
        return "놓친 속보로 신고했어요. 비슷한 경우 AI가 참고해 보낼게요."

    def feedback_view(self, chat_id=None) -> tuple[str, None]:
        """이 채팅에서 들어온 신고만 보여 준다 (다른 채팅 사람의 이름·신고는 보이지 않게)."""
        if self.journal is None:
            return "신고 기록이 꺼져 있어요.", None
        counts = self.journal.feedback_counts(chat_id=chat_id)
        items = self.journal.recent_feedback(chat_id=chat_id)
        if not items:
            return ("최근 7일 동안 이 채팅에서 들어온 오판 신고가 없어요.\n"
                    "속보 아래 [🔁 이미 받은 소식이에요] 버튼이나 /why 답의 [📮 놓친 속보로 신고] 버튼으로 신고할 수 있어요."), None
        lines = [f"이 채팅의 최근 7일 오판 신고: 중복 {counts.get('duplicate', 0)}건, 놓침 {counts.get('missed', 0)}건", ""]
        for f in items:
            kind = "중복" if f["kind"] == "duplicate" else "놓침"
            why = f" ({REASONS.get(f['reason'], '')})" if f["kind"] == "missed" and f["reason"] in REASONS else ""
            lines.append(f"• {f['at'].astimezone(dl.KST):%m/%d %H:%M} {kind}{why}: {f['core']}")
            if f["compared"] and (f["kind"] == "missed" or f["reason"] == "followup"
                                  or comparable(f["core"], f["compared"][0])):
                lines.append(f"   비교한 속보: {f['compared'][0]}")
        lines.append("\n신고는 서버의 sokbo.db(feedback 표)에 쌓이고, 최근 신고는 AI가 같은 소식·새 사실을 "
                     "판단할 때 예시로 함께 봐요.")
        return "\n".join(lines), None

    def welcome(self, chat_id) -> str:
        if str(chat_id) in self.chat_ids():
            return "안녕하세요! 이 채팅으로 속보를 보내고 있어요.\n\n" + HELP_TEXT
        return ("안녕하세요! 이 채팅은 아직 받는 목록에 없어요.\n"
                f"서버의 .env 에 TELEGRAM_CHAT_ID={chat_id} 를 넣고 봇을 다시 시작하면 속보가 와요.\n"
                "(여러 곳이면 쉼표로 이어 씁니다)")

    def on_text(self, chat_id, text: str, free_text: bool = False,
                use_llm: bool = True) -> tuple[str, dict | None] | None:
        """free_text: 명령이 아닌 말도 무슨 기능을 원하는지 살펴볼지.
        use_llm: 규칙으로 못 알아들은 말을 AI에게 물을지 (그룹에서 봇을 부르지 않은 말은 규칙만)."""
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
                arg = re.sub(r"^\s*(키워드|주제)?\s*(추가|등록)?\s*[:：]?", "", text[2:])
            if arg.strip() in ("목록", "보기", "리스트"):
                return self.mute_view(chat_id)
            return self.mute(chat_id, parse_keywords(arg))
        if cmd == "recent" or (not cmd and text.startswith("최근") and "요약" not in text):
            return self.recent_view(chat_id), None
        if cmd == "start":
            return self.welcome(chat_id), None
        if cmd in ("help", "도움말"):
            return HELP_TEXT, None
        if cmd in ("watch", "관심"):
            if arg.strip() in ("목록", "보기", "리스트"):
                return self.watch_view(chat_id)
            return self.watch(chat_id, parse_keywords(arg))
        if cmd in ("unwatch", "관심해제"):
            return self.unwatch(chat_id, parse_keywords(arg))
        if cmd in ("quiet", "방해금지"):
            return self.quiet(chat_id, arg)
        if cmd in ("summary", "요약", "digest"):  # digest: 예전 이름 (메뉴에는 없음)
            return self.summary(chat_id, arg)
        if cmd in ("why", "왜"):
            return self.why(chat_id, arg)
        if cmd in ("feedback", "신고"):
            return self.feedback_view(chat_id)
        if not cmd and free_text:
            routed = self.route(text, use_llm)
            if routed:
                return self.on_text(chat_id, "/" + " ".join(x for x in routed if x))
            intent = parse_intent(text)  # 규칙만 (AI에게는 route에서 이미 물었다)
            if intent:
                action, kws = intent
                return {"add": self.mute, "remove": self.unmute, "watch": self.watch,
                        "unwatch": self.unwatch}[action](chat_id, kws)
        return None  # 그 밖의 대화에는 답하지 않는다 (그룹에서 시끄럽지 않게)


def _migration(u: dict) -> tuple | None:
    """그룹이 슈퍼그룹으로 바뀌었다는 알림이면 (예전 ID, 새 ID). 예전 그룹과 새 그룹 양쪽에서 온다."""
    m = u.get("message") or {}
    cid = (m.get("chat") or {}).get("id")
    if m.get("migrate_to_chat_id"):
        return cid, m["migrate_to_chat_id"]
    if m.get("migrate_from_chat_id"):
        return m["migrate_from_chat_id"], cid
    return None


class UpdateListener:
    """getUpdates 롱폴링으로 명령·버튼을 받아 답한다. 끊기면 다시 시도한다 (최대 60초 간격)."""

    def __init__(self, api: TelegramAPI, responder: Responder, on_migrate=None):
        self.api = api
        self.on_migrate = on_migrate  # 선택: (예전 ID, 새 ID) → 그룹 ID가 바뀌었을 때 부른다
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
            if (chat_id is None or not data.startswith(("cat:", "unmute:", "unwatch:", "unsum:", "fb:"))
                    or not self.registered(chat_id)):
                self.api.answer_callback(q["id"])
                return
            if data.startswith("fb:"):
                self.on_feedback(q, chat_id, m, data)
                return
            if data.startswith("unwatch:"):
                try:
                    text, kb = self.responder.unwatch_index(chat_id, int(data[8:]))
                except ValueError:
                    text, kb = self.responder.watch_view(chat_id)
            elif data.startswith("unsum:"):
                text, kb = self.responder.summary_remove(chat_id, data[6:])
            elif data.startswith("unmute:"):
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
        moved = _migration(u)
        if moved:
            if self.on_migrate:
                self.on_migrate(*moved)
            return
        if not m or "text" not in m:
            return
        cid = m["chat"]["id"]
        text = m["text"]
        called = m["chat"].get("type") == "private"
        if not called:
            # 그룹: @봇이름·"속보봇아"로 부르거나 봇 메시지에 답장한 말은 AI까지 써서 알아듣고,
            # 그 밖의 말은 분명한 요청("최근 기사 보여줘", "손흥민 소식 그만")만 규칙으로 알아듣는다 (AI 비용·오작동 방지).
            # 텔레그램 Group Privacy가 켜져 있으면 그룹의 일반 말은 아예 봇에게 오지 않는다 (README 참고).
            mention = f"@{self.username}".lower() if self.username else ""
            if mention and mention in text.lower():
                text = re.sub(re.escape(mention), " ", text, flags=re.I).strip()
                called = True
            if CALL_RE.match(text):
                text = CALL_RE.sub("", text, count=1).strip()
                called = True
            reply_from = ((m.get("reply_to_message") or {}).get("from") or {}).get("id")
            if self.bot_id is not None and reply_from == self.bot_id:
                called = True
        if not self.registered(cid):
            # 받는 목록에 없는 채팅: /start 에만 등록 방법(채팅 번호)을 알려 주고 나머지는 답하지 않는다
            # (AI 호출 한도를 쓰거나, 설정·신고 기록을 남기거나, 다른 채팅의 기록을 보지 못하게)
            if re.match(r"^/start(@\w+)?(\s|$)", text.strip(), re.I):
                self.api.send_message(cid, self.responder.welcome(cid), reply_to=m.get("message_id"))
            else:
                log.info("받는 목록에 없는 채팅 %s 의 말은 답하지 않음: %r", cid, text[:40])
            return
        r = self.responder.on_text(cid, text, free_text=True, use_llm=called)
        if r is None and m["chat"].get("type") == "private":
            r = (HELP_TEXT, None)  # 1:1 채팅에서는 모르는 말에 도움말로 답한다
        if r is None and called and m["chat"].get("type") != "private" and not text.startswith("/"):
            r = ("무엇을 원하시는지 잘 모르겠어요. /help 로 할 수 있는 일을 볼 수 있어요.", None)
        if r:
            log.info("텔레그램 채팅 %s 요청 %r → %s", cid, text[:60], r[0].split("\n", 1)[0][:60])
            if isinstance(r[0], HTML):  # 긴 요약은 태그가 잘리지 않게 줄 단위로 나눠 보낸다
                for part in dl.chunk_lines(r[0]):
                    self.api.send_message(cid, HTML(part), reply_to=m.get("message_id"))
            else:
                self.api.send_message(cid, r[0], r[1], reply_to=m.get("message_id"))

    def registered(self, chat_id) -> bool:
        """TELEGRAM_CHAT_ID(받는 목록)에 있는 채팅인지."""
        return str(chat_id) in {str(c) for c in self.responder.chat_ids()}

    def on_feedback(self, q: dict, chat_id, m: dict, data: str) -> None:
        _, kind, ref = (data.split(":", 2) + ["", ""])[:3]
        try:
            num = int(ref)
        except ValueError:
            self.api.answer_callback(q["id"])
            return
        user = q.get("from") or {}
        if kind == "dup":
            text = self.responder.report_duplicate(chat_id, user, num, m.get("text", ""))
            done = {"inline_keyboard": [[{"text": "✅ 중복 신고됨", "callback_data": data}]]}
            try:
                self.api.edit_markup(chat_id, m["message_id"], done)
            except (TelegramError, KeyError) as e:
                log.info("신고 버튼 바꾸기 실패: %s", e)
        else:
            text = self.responder.report_missed(chat_id, user, num)
        self.api.answer_callback(q["id"], text)

    def poll_once(self) -> None:
        # 그룹 ID 변경을 먼저 처리해야 새 ID로 온 '추가됨' 알림에 "받는 목록에 없어요"라고 답하지 않는다
        for u in sorted(self.api.get_updates(self.offset), key=lambda u: _migration(u) is None):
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
            if not me.get("can_read_all_group_messages"):
                log.info("텔레그램 Group Privacy 켜짐: 그룹에서는 명령과 봇 메시지에 답장한 말만 봇에게 옵니다 "
                         "(말로 하는 요청을 그룹에서도 받으려면 봇을 그룹 관리자로 지정)")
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
