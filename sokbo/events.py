"""같은 사건 묶기. 제목의 글자 2-gram 유사도와 숫자 일치로 판단한다 (지침 4장 1·2항)."""

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

log = logging.getLogger("sokbo.events")

_NON_WORD = re.compile(r"[^0-9A-Za-z가-힣%.]+")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_NUMBER_UNIT = re.compile(r"\d+(?:[.,]\d+)*[가-힣%]?")

_INDEXES = ("코스피", "코스닥")
_CLOSE = re.compile(r"마감|마쳤|마쳐|마친")


def closed_indexes(title: str) -> set[str]:
    """마감 수치를 전한 지수. '코스닥, 0.47% 오른 746.92에 마감' → {'코스닥'}. 마감 소식이 아니면 빈 집합."""
    if not (_CLOSE.search(title) and _NUMBER.search(title)):
        return set()
    return {i for i in _INDEXES if i in title}


def bigrams(text: str) -> set[str]:
    s = _NON_WORD.sub("", text)
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def similarity(a: str, b: str) -> float:
    ga, gb = bigrams(a), bigrams(b)
    if not ga or not gb:
        return 0.0
    score = len(ga & gb) / len(ga | gb)
    na, nb = set(_NUMBER.findall(a)), set(_NUMBER.findall(b))
    if na and nb and na.isdisjoint(nb):
        score *= 0.5  # 숫자가 전혀 다르면 다른 사건일 가능성이 크다
    return score


def containment(a: str, b: str) -> float:
    """짧은 쪽 제목이 긴 쪽에 얼마나 들어 있는지. 후속 보도는 내용이 늘어나므로 이것으로 비교한다."""
    ga, gb = bigrams(a), bigrams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / min(len(ga), len(gb))


@dataclass
class Event:
    id: int
    first_title: str
    first_source: str
    first_link: str
    first_published: datetime
    sources: list[str] = field(default_factory=list)
    sent_cores: list[str] = field(default_factory=list)  # 지금까지 보낸 내용(대표·후속·정정)
    updated_at: datetime | None = None
    category: str = ""   # 분야 (정치·경제 등). 정정·후속도 이 분야로 보낸다

    def best_match(self, core: str) -> float:
        return max((similarity(core, c) for c in self.sent_cores), default=0.0)

    def coverage(self, core: str) -> float:
        """새 제목의 글자 중 지금까지 보낸 제목 전체에 이미 나온 비율 (1.0이면 전부 보낸 내용)."""
        grams = bigrams(core)
        return len(grams & set().union(*(bigrams(c) for c in self.sent_cores))) / len(grams)

    def has_new_number(self, core: str) -> bool:
        """보낸 제목에 없던 숫자가 있는지. '3명'과 '3층'은 다른 숫자로 본다."""
        sent = set().union(*(_NUMBER_UNIT.findall(c) for c in self.sent_cores))
        return not set(_NUMBER_UNIT.findall(core)) <= sent


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    first_title TEXT, first_source TEXT, first_link TEXT, first_published TEXT,
    sources TEXT, sent_cores TEXT, updated_at TEXT
);
"""


class EventStore:
    def __init__(self, db: sqlite3.Connection, threshold: float = 0.4, window_hours: float = 6,
                 llm=None, llm_low: float = 0.15, llm_candidates: int = 2, llm_recent: int = 60):
        self.db = db
        self.llm = llm            # 선택: LLMClient. 애매한 구간에서만 묻는다
        self.llm_low = llm_low    # 이 점수 이상 ~ threshold 미만이 "애매한 구간"
        self.llm_candidates = llm_candidates
        self.llm_recent = llm_recent  # 이미 보낸 소식인지 물을 때 보여 줄 최근 사건 수
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(events)")}
        if "category" not in cols:  # 이전 버전 DB에 분야 칸 추가
            self.db.execute("ALTER TABLE events ADD COLUMN category TEXT DEFAULT ''")
            self.db.commit()
        self.threshold = threshold
        self.last_by_ai = False   # 마지막 find가 AI 판단으로 찾았는지 (/why 설명용)
        self.window = timedelta(hours=window_hours)

    def _row(self, r) -> Event:
        return Event(id=r[0], first_title=r[1], first_source=r[2], first_link=r[3],
                     first_published=datetime.fromisoformat(r[4]), sources=json.loads(r[5]),
                     sent_cores=json.loads(r[6]), updated_at=datetime.fromisoformat(r[7]),
                     category=r[8] or "")

    def recent(self, now: datetime) -> list[Event]:
        cutoff = (now - self.window).isoformat()
        rows = self.db.execute("SELECT * FROM events WHERE updated_at >= ?", (cutoff,)).fetchall()
        return [self._row(r) for r in rows]

    def find(self, core: str, now: datetime, followup: bool = False) -> tuple[Event | None, float]:
        """같은 사건을 찾는다. 후속·정정 기사는 제목이 길어지므로 포함도(0.6 이상)로도 인정한다."""
        self.last_by_ai = False
        events = self.recent(now)
        if not followup:
            # 코스피와 코스닥 마감은 서로 다른 소식이다. 아직 마감을 안 보낸 지수가 있으면 새 소식으로 본다
            sent = set().union(*(closed_indexes(c) for ev in events for c in ev.sent_cores))
            if closed_indexes(core) - sent:
                return None, 0.0
        scored = []
        for ev in events:
            s = ev.best_match(core)
            if followup:
                s = max(s, max((containment(core, c) for c in ev.sent_cores), default=0.0) * self.threshold / 0.6)
            scored.append((s, ev))
        scored.sort(key=lambda x: x[0], reverse=True)
        if scored and scored[0][0] >= self.threshold:
            return scored[0][1], scored[0][0]
        if self.llm is not None and not followup:
            return self._find_already_sent(core, [ev for _, ev in scored])
        # 규칙으로는 애매한 후보만 LLM에게 묻는다 (상위 몇 개만, 크레딧 절약)
        if self.llm is not None:
            for s, ev in [x for x in scored if x[0] >= self.llm_low][: self.llm_candidates]:
                if self.llm.same_event(core, ev.sent_cores[0]) is True:
                    self.last_by_ai = True
                    return ev, s
        return None, (scored[0][0] if scored else 0.0)

    def _find_already_sent(self, core: str, events: list[Event]) -> tuple[Event | None, float]:
        """글자가 달라도 같은 소식이면 찾는다. 최근 보낸 제목 전체를 LLM에게 한 번에 보여 준다."""
        events = sorted(events, key=lambda e: e.id)[-self.llm_recent:]
        if events:
            n = self.llm.already_sent(core, [" / ".join(e.sent_cores) for e in events])
            if n:
                log.info("AI 판단: 이미 보낸 소식이라 안 보냄: %s (보낸 속보: %s)", core, events[n - 1].first_title)
                self.last_by_ai = True
                return events[n - 1], 1.0
        return None, 0.0

    def create(self, core: str, source: str, link: str, published: datetime, now: datetime,
               category: str = "") -> Event:
        cur = self.db.execute(
            "INSERT INTO events (first_title, first_source, first_link, first_published, sources, sent_cores,"
            " updated_at, category) VALUES (?,?,?,?,?,?,?,?)",
            (core, source, link, published.isoformat(), json.dumps([source], ensure_ascii=False),
             json.dumps([core], ensure_ascii=False), now.isoformat(), category),
        )
        self.db.commit()
        return Event(cur.lastrowid, core, source, link, published, [source], [core], now, category)

    def save(self, ev: Event, now: datetime) -> None:
        ev.updated_at = now
        self.db.execute("UPDATE events SET sources=?, sent_cores=?, updated_at=? WHERE id=?",
                        (json.dumps(ev.sources, ensure_ascii=False),
                         json.dumps(ev.sent_cores, ensure_ascii=False), now.isoformat(), ev.id))
        self.db.commit()

    def prune(self, now: datetime, days: int = 7) -> None:
        """오래된 사건 기록을 지워 DB가 계속 커지지 않게 한다."""
        self.db.execute("DELETE FROM events WHERE updated_at < ?", ((now - timedelta(days=days)).isoformat(),))
        self.db.commit()
