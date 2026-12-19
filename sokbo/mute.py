"""받지 않을 키워드(주제) 설정과 걸러내기.

- 채팅·방마다 "받지 않을 키워드" 목록을 room_prefs.json에 저장한다 (분야 설정과 같은 파일, 키 앞에 mute: 를 붙임).
- 발송 전에 속보 제목에 그 키워드가 있으면 보내지 않는다 (띄어쓰기·대소문자 무시).
- LLM이 켜져 있으면 키워드가 글자 그대로 없어도 같은 주제인지 LLM이 판단한다
  (예: 키워드 "이스라엘" → "네타냐후 총리, 가자지구 휴전 거부"도 거름). 판단하지 못하면 보낸다.
- 사용자가 "이스라엘 소식은 이제 그만" 처럼 말하면 키워드를 뽑아 등록한다.
  LLM이 있으면 LLM이 뜻과 키워드를 뽑고, 없거나 실패하면 간단한 문장 규칙으로 뽑는다.
"""

import json
import logging
import re
import threading

log = logging.getLogger("sokbo.mute")

PREF_KEY = "mute:"      # room_prefs.json 키 앞에 붙인다 (예: mute:tg:12345, mute:<카카오 방 키>)
WATCH_KEY = "watch:"    # 관심 키워드 (꼭 받을 주제). 같은 파일에 watch:tg:12345 로 저장
KEYWORD_MAX = 20        # 키워드 하나의 최대 글자 수
LIST_MAX = 50
INTENT_MAX = 10         # 말로 한 번에 넣고 뺄 수 있는 키워드 수           # 채팅 하나에 저장할 최대 키워드 수

TOPIC_PROMPT = (
    "사용자가 받지 않기로 한 주제(키워드) 목록과 뉴스 속보 제목이 주어진다. "
    "제목이 그 주제 중 하나를 직접 다루는 소식이면 그 주제를 답하라. "
    "주제의 인물·단체·사건·장소 자체에 관한 소식일 때만 해당한다. "
    "단어가 스치듯 연관되거나 같은 분야일 뿐인 소식은 해당하지 않는다. "
    '반드시 JSON 한 줄로만 답하라: {"topic": "주제"} 또는 {"topic": null}'
)

WATCH_PROMPT = TOPIC_PROMPT.replace("받지 않기로 한 주제", "꼭 받겠다고 등록한 관심 주제")

INTENT_PROMPT = (
    "속보 알림 봇에게 사용자가 한 말이 주어진다. 다음 중 하나로 판단하라.\n"
    "- add: 특정 주제·인물·키워드의 속보를 앞으로 받지 않겠다는 말 (예: '연예 뉴스 그만', '손흥민 소식 빼줘')\n"
    "- remove: 전에 뺀 주제·키워드를 다시 받겠다는 말 (예: '손흥민 다시 보내줘', '이스라엘 제외 풀어')\n"
    "- watch: 특정 주제의 속보는 분야 설정과 상관없이 꼭 받겠다는 말 (예: '삼성전자 소식은 꼭 알려줘')\n"
    "- unwatch: 꼭 받기로 한 관심 주제를 풀겠다는 말 (예: '삼성전자 관심 해제', '삼성전자는 꼭 안 보내도 돼')\n"
    "- none: 그 밖의 말\n"
    "여러 개를 쉼표로 늘어놓으면 모두 keywords에 넣는다 (예: 'ai, 삼성전자, 손흥민 관심키워드로' → watch, 세 개). "
    "keywords에는 기사 제목에 그대로 나올 짧은 명사(사람·단체·지명·사건 이름)를 넣는다. "
    "'소식', '뉴스', '관련', '속보' 같은 말은 빼라.\n"
    '반드시 JSON 한 줄로만 답하라: {"action": "add", "keywords": ["키워드"]}'
)

_NOUN_TAIL = r"(?:\s*(?:관련|소식|뉴스|속보|기사|얘기|이야기|내용|건|쪽))*"
_PARTICLE = r"(?:\s*(?:은|는|이|가|을|를|도|좀|만))?"
_ADD_RE = re.compile(r"^(?:이제\s*)?(.+?)" + _NOUN_TAIL + _PARTICLE +
                     r"\s*(?:이제\s*|더\s*이상\s*|더는\s*|앞으로\s*)?"
                     r"(?:그만|빼|제외|차단|거르|걸러|싫|안\s*받|받지\s*않|받지\s*마|안\s*보내|보내지\s*마|안\s*봐|보기\s*싫)")
_WATCH_RE = re.compile(r"^(?:이제\s*)?(.+?)" + _NOUN_TAIL + _PARTICLE +
                       r"\s*(?:꼭|반드시|무조건|항상|빠짐없이)\s*(?:알려|보내|받|챙겨)")
# "ai, 삼성전자, 손흥민 관심키워드로", "삼성전자 관심 등록", "관심 키워드 추가 ai, 삼성전자"
_WATCH2_RE = re.compile(r"^(.+?)" + _NOUN_TAIL + _PARTICLE +
                        r"\s*관심\s*(?:키워드|주제|목록)?\s*(?:로|으로|에)?\s*(?:등록|추가|넣|해|설정|$)")
_WATCH3_RE = re.compile(r"^관심\s*(?:키워드|주제)?\s*(?:추가|등록)\s*[:：]?\s*(.+)$")
_ADD2_RE = re.compile(r"^(?:제외|받지\s*않을)\s*(?:키워드|주제)?\s*(?:추가|등록)\s*[:：]?\s*(.+)$")
_UNWATCH_RE = re.compile(r"^(.+?)" + _NOUN_TAIL + _PARTICLE + r"\s*(?:관심\s*(?:해제|취소|끄|빼)|꼭\s*안\s*(?:보내|알려))")
_REMOVE_RE = re.compile(r"^(?:이제\s*)?(.+?)" + _NOUN_TAIL + _PARTICLE +
                        r"\s*(?:다시\s*(?:받|보내|알려|보여)|제외\s*(?:해제|풀|취소|빼)|차단\s*(?:해제|풀))")


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


def clean_keyword(k: str) -> str:
    k = re.sub(r"[\"'“”‘’\[\]<>()]", "", str(k)).strip(" .,!?~")
    return k[:KEYWORD_MAX].strip()


def parse_keywords(text: str) -> list[str]:
    """'/제외' 뒤의 글 → 키워드 목록. 쉼표가 있으면 쉼표로, 없으면 띄어쓰기로 나눈다."""
    parts = text.split(",") if "," in text else text.split()
    out = []
    for p in parts:
        k = clean_keyword(p)
        if k and norm(k) not in (norm(x) for x in out):
            out.append(k)
    return out


def literal_hit(title: str, keywords: list[str]) -> str | None:
    t = norm(title)
    for k in keywords:
        if norm(k) and norm(k) in t:
            return k
    return None


def rule_intent(text: str) -> tuple[str, list[str]] | None:
    """LLM 없이 쓰는 문장 규칙. ('add'|'remove', [키워드]) 또는 None."""
    s = text.strip().rstrip(".!?~ ")
    for action, rx in (("unwatch", _UNWATCH_RE), ("watch", _WATCH3_RE), ("add", _ADD2_RE), ("watch", _WATCH_RE),
                       ("watch", _WATCH2_RE), ("remove", _REMOVE_RE), ("add", _ADD_RE)):
        m = rx.match(s)
        if m:
            kws = parse_keywords(m.group(1))
            if kws and len(kws) <= INTENT_MAX:
                return action, kws
    return None


def parse_intent(text: str, llm=None) -> tuple[str, list[str]] | None:
    """사용자의 말이 키워드 제외(add)·해제(remove)·관심(watch)·관심 해제(unwatch) 요청이면 (뜻, 키워드), 아니면 None."""
    if llm is not None:
        out = llm.chat(INTENT_PROMPT, f"사용자의 말: {text[:300]}", max_tokens=300)
        if out:
            try:
                d = json.loads(out[out.index("{"):out.rindex("}") + 1])
                action = d.get("action")
                kws = [clean_keyword(k) for k in d.get("keywords") or [] if clean_keyword(k)]
                if action == "none":
                    return None
                if action in ("add", "remove", "watch", "unwatch") and kws:
                    return action, kws[:INTENT_MAX]
            except (ValueError, AttributeError, json.JSONDecodeError):
                log.warning("LLM 제외 요청 해석 실패: %r", out[:80])
    return rule_intent(text)


class MuteFilter:
    """제목이 받지 않을 키워드(주제)에 걸리는지 판단한다. LLM 판단은 (제목, 키워드 목록)마다 한 번만 묻는다."""

    def __init__(self, llm=None, prompt: str = TOPIC_PROMPT):
        self.llm = llm
        self.prompt = prompt
        self._cache: dict[tuple, str | None] = {}
        self._lock = threading.Lock()

    def blocked(self, title: str, keywords: list[str]) -> str | None:
        """걸린 키워드(주제)를, 걸리지 않으면 None을 돌려준다."""
        if not keywords:
            return None
        hit = literal_hit(title, keywords)
        if hit or self.llm is None:
            return hit
        key = (title, tuple(sorted(norm(k) for k in keywords)))
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        topics = "\n".join(f"- {k}" for k in keywords)
        out = self.llm.chat(self.prompt, f"주제:\n{topics}\n\n제목: {title}", max_tokens=300)
        found = None
        if out:
            try:
                t = json.loads(out[out.index("{"):out.rindex("}") + 1]).get("topic")
                if t:
                    found = next((k for k in keywords if norm(k) == norm(str(t))), None)
            except (ValueError, AttributeError, json.JSONDecodeError):
                log.warning("LLM 주제 판단 해석 실패: %r", out[:80])
        else:
            return None  # 판단 못 함: 보내고, 다음에 다시 묻는다
        with self._lock:
            if len(self._cache) > 2000:
                self._cache.clear()
            self._cache[key] = found
        return found


class MuteList:
    """채팅·방별 받지 않을 키워드. RoomPrefs(room_prefs.json)에 함께 저장한다."""

    def __init__(self, prefs, key: str = PREF_KEY):
        self.prefs = prefs
        self.key = key   # WATCH_KEY 를 주면 관심 키워드 목록이 된다

    def get(self, room: str) -> list[str]:
        return (self.prefs.get(self.key + room) if self.prefs else None) or []

    def add(self, room: str, keywords: list[str]) -> list[str]:
        """새로 추가된 키워드만 돌려준다."""
        cur = self.get(room)
        have = {norm(k) for k in cur}
        new = [k for k in keywords if norm(k) and norm(k) not in have]
        new = new[:max(0, LIST_MAX - len(cur))]
        if new and self.prefs:
            self.prefs.set(self.key + room, cur + new)
        return new

    def remove(self, room: str, keywords: list[str]) -> list[str]:
        """지운 키워드를 돌려준다. '전체'면 모두 지운다."""
        cur = self.get(room)
        if any(k in ("전체", "모두", "다") for k in keywords):
            gone = cur
        else:
            drop = {norm(k) for k in keywords}
            gone = [k for k in cur if norm(k) in drop]
        if gone and self.prefs:
            rest = [k for k in cur if k not in gone]
            self.prefs.set(self.key + room, rest or None)
        return gone


def describe(keywords: list[str]) -> str:
    return ", ".join(keywords) if keywords else "없음"
