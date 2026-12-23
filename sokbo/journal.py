"""판단 기록과 오판 신고 (sokbo.db의 decisions·feedback 표).

- decisions: 기사마다 보냈는지, 안 보냈다면 왜인지 (말머리·시각·같은 소식·새 사실 없음),
  그리고 채팅마다 분야·제외 키워드 때문에 거른 기록. /why 키워드 가 이것을 읽어 답한다.
- feedback: 속보 아래 "이미 받은 소식이에요" 버튼, /why 답의 "놓친 속보로 신고" 버튼으로 모은 오판 신고.
  최근 신고는 AI가 같은 소식·새 사실을 판단할 때 예시로 함께 보여 준다 (모델을 재학습하지는 않는다).

수집 루프와 텔레그램 답장 스레드가 함께 쓰므로 연결 하나를 잠금으로 보호한다.
"""

import json
import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from .events import comparable

log = logging.getLogger("sokbo.journal")

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    title TEXT, core TEXT, source TEXT, link TEXT, published TEXT,
    verdict TEXT NOT NULL,   -- sent / skip
    reason TEXT NOT NULL,
    detail TEXT DEFAULT '',
    event_id INTEGER DEFAULT 0,
    chat_id TEXT DEFAULT ''  -- 비면 모든 채팅 공통 판단(파이프라인), 있으면 그 채팅만의 판단
);
CREATE INDEX IF NOT EXISTS idx_decisions_at ON decisions(at);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    chat_id TEXT, user_id TEXT, user_name TEXT,
    kind TEXT NOT NULL,      -- duplicate(중복이었어요) / missed(놓쳤어요)
    reason TEXT DEFAULT '',  -- 봇이 내린 판단 (missed일 때: duplicate, no_new_info, category ...)
    core TEXT,               -- 신고한 속보 제목
    compared TEXT DEFAULT '' -- 비교한 이미 보낸 제목(들), JSON 목록
);
"""

# 이유 코드 → 사람이 읽는 설명
REASONS = {
    "sent": "보냈어요",
    "grouped": "같은 때 나온 다른 언론사 속보와 묶어 '외 N곳'으로 보냈어요",
    "label": "제목에 [속보]·[긴급] 같은 속보 말머리가 없어요",
    "excluded": "사진·영상·칼럼처럼 보내지 않는 말머리예요",
    "conditional": "[단독]·[특징주] 같은 말머리는 지금 설정에서 보내지 않아요",
    "old": "발행된 지 오래된 기사예요",
    "followup_unsent": "보낸 적 없는 사건의 (종합)·정정 기사라 따로 보내지 않아요",
    "duplicate": "이미 보낸 소식과 같다고 봤어요",
    "no_new_info": "이미 보낸 소식의 후속인데 새 사실이 없다고 봤어요",
    "market_daily": "환율·주식 시황은 항목마다 하루 한 번만 보내는데 오늘 이미 보냈어요",
    "market_hours": "환율·주식 시황은 오전에만 보내요",
    "category": "이 채팅에서 꺼 둔 분야예요",
    "muted": "이 채팅에서 받지 않기로 한 키워드에 걸렸어요",
    "failed": "보내려다 텔레그램 오류로 실패했어요",
    "startup": "봇을 처음 켰을 때 이미 올라와 있던 기사이거나 판단 기록이 없는 기사라 보내지 않았어요",
}
AI_REASONS = ("duplicate", "no_new_info")  # AI(또는 제목 비교)가 판단한 것: 신고가 판단 기준 예시가 된다


@dataclass
class Decision:
    id: int
    at: datetime
    title: str
    core: str
    source: str
    link: str
    published: datetime | None
    verdict: str
    reason: str
    detail: str
    event_id: int
    chat_id: str

    def explain(self) -> str:
        text = REASONS.get(self.reason, self.reason)
        return f"{text} ({self.detail})" if self.detail else text


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class Journal:
    def __init__(self, path: str = "sokbo.db"):
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)

    # ---- 기록 -------------------------------------------------------------
    def record(self, *, title: str = "", core: str = "", source: str = "", link: str = "",
               published: datetime | None = None, verdict: str, reason: str, detail: str = "",
               event_id: int = 0, chat_id: str = "", now: datetime | None = None) -> int:
        now = now or datetime.now().astimezone()
        try:
            with self.lock:
                cur = self.db.execute(
                    "INSERT INTO decisions (at, title, core, source, link, published, verdict, reason, detail,"
                    " event_id, chat_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (now.isoformat(), title, core, source, link, published.isoformat() if published else None,
                     verdict, reason, detail, event_id or 0, str(chat_id or "")))
                self.db.commit()
                return cur.lastrowid
        except sqlite3.Error as e:  # 기록 실패가 발송을 막지 않게 한다
            log.warning("판단 기록 실패: %s", e)
            return 0

    def get(self, decision_id: int) -> Decision | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
        return self._row(r) if r else None

    def _row(self, r) -> Decision:
        return Decision(r[0], _dt(r[1]), r[2] or "", r[3] or "", r[4] or "", r[5] or "", _dt(r[6]),
                        r[7], r[8], r[9] or "", r[10] or 0, r[11] or "")

    # ---- /why ------------------------------------------------------------
    def search(self, keyword: str, chat_id, now: datetime | None = None, hours: float = 24,
               limit: int = 5) -> tuple[list[tuple[Decision, Decision | None]], list[tuple]]:
        """키워드(띄어 쓴 말 모두)가 제목에 든 기사의 판단을 최근 것부터.

        돌려주는 값: ([(공통 판단, 이 채팅의 판단 또는 None)], [판단 기록이 없는 수집 기사 (제목, 언론사, 링크, 발행)])
        """
        now = now or datetime.now().astimezone()
        since = (now - timedelta(hours=hours)).isoformat()
        words = [w for w in keyword.split() if w]
        if not words:
            return [], []
        like = " AND ".join("title LIKE ?" for _ in words)
        args = [f"%{w}%" for w in words]
        with self.lock:
            rows = self.db.execute(
                f"SELECT * FROM decisions WHERE at >= ? AND chat_id = '' AND {like} ORDER BY id DESC",
                [since, *args]).fetchall()
            chat_rows = self.db.execute(
                "SELECT * FROM decisions WHERE at >= ? AND chat_id = ? ORDER BY id DESC",
                (since, str(chat_id))).fetchall()
            try:
                collected = self.db.execute(
                    f"SELECT title, source, link, published FROM articles WHERE collected_at >= ? AND {like}"
                    " ORDER BY collected_at DESC LIMIT 50", [since, *args]).fetchall()
            except sqlite3.OperationalError:  # articles 표가 없는 DB (테스트 등)
                collected = []
        per_chat, per_event = {}, {}
        for r in chat_rows:
            d = self._row(r)
            per_chat.setdefault(d.link, d)
            per_event.setdefault(d.event_id, d)
        found, seen = [], set()
        for r in rows:
            d = self._row(r)
            if d.link in seen:
                continue
            seen.add(d.link)
            mine = per_chat.get(d.link) if d.verdict == "sent" else None
            if d.reason == "grouped":  # 묶여서 대표 기사로 나간 경우: 대표가 이 채팅에 갔는지
                mine = per_event.get(d.event_id)
            found.append((d, mine))
        judged = {d.link for d, _ in found}
        from .models import normalize_link
        judged_keys = {normalize_link(x) for x in judged if x}
        unjudged = [c for c in collected if normalize_link(c[2]) not in judged_keys]
        return found[:limit], unjudged[:max(0, limit - len(found[:limit]))]

    def event_cores(self, event_id: int) -> list[str]:
        """그 사건으로 지금까지 보낸 제목들 (events 표)."""
        try:
            with self.lock:
                r = self.db.execute("SELECT sent_cores FROM events WHERE id=?", (event_id,)).fetchone()
        except sqlite3.OperationalError:
            return []
        return json.loads(r[0]) if r and r[0] else []

    def recent_sent(self, chat_id, before: datetime | None = None, hours: float = 6,
                    exclude_event: int = 0) -> list[str]:
        """이 채팅에 최근 보낸 속보 제목들 (최근 것부터)."""
        before = before or datetime.now().astimezone()
        with self.lock:
            rows = self.db.execute(
                "SELECT core FROM decisions WHERE chat_id=? AND verdict='sent' AND at >= ? AND at <= ?"
                " AND event_id != ? ORDER BY id DESC LIMIT 100",
                (str(chat_id), (before - timedelta(hours=hours)).isoformat(), before.isoformat(),
                 exclude_event or -1)).fetchall()
        return [r[0] for r in rows if r[0]]

    def sent_at(self, chat_id, event_id: int, core: str) -> datetime | None:
        """이 채팅에 그 속보를 보낸 시각. 기록이 없으면 None."""
        with self.lock:
            r = self.db.execute(
                "SELECT at FROM decisions WHERE chat_id=? AND verdict='sent' AND event_id=? AND core=?"
                " ORDER BY id LIMIT 1", (str(chat_id), event_id, core)).fetchone()
        return _dt(r[0]) if r else None

    def move_chat(self, old: str, new: str) -> None:
        """그룹 ID가 바뀌었을 때 발송 기록과 신고를 새 ID로 옮긴다."""
        with self.lock:
            self.db.execute("UPDATE decisions SET chat_id=? WHERE chat_id=?", (new, old))
            self.db.execute("UPDATE feedback SET chat_id=? WHERE chat_id=?", (new, old))
            self.db.commit()

    def recent_rendered(self, chat_id, limit: int = 3) -> list[str]:
        """이 채팅에 보낸 최근 속보를 발송 형식으로 (최근 것부터). 봇이 다시 켜져도 남아 있다."""
        with self.lock:
            rows = self.db.execute(
                "SELECT core, source, link, published, detail FROM decisions WHERE chat_id=? AND verdict='sent'"
                " ORDER BY id DESC LIMIT ?", (str(chat_id), limit)).fetchall()
        out = []
        for core, source, link, published, detail in rows:
            label = (detail or "[속보]").split(" ", 1)[0]
            star = "⭐ " if " 관심 " in f" {detail} " else ""
            when = _dt(published)
            out.append(f"{star}{label} {core}\n- 출처: {source}\n"
                       f"- 시각: {when.strftime('%Y-%m-%d %H:%M') if when else '-'}\n- 링크: {link}")
        return out

    # ---- 오판 신고 ---------------------------------------------------------
    def add_feedback(self, *, chat_id, user_id="", user_name="", kind: str, reason: str = "", core: str,
                     compared: list[str] | None = None, now: datetime | None = None) -> bool:
        """신고를 저장한다. 같은 사람이 같은 속보를 같은 종류로 이미 신고했으면 False."""
        now = now or datetime.now().astimezone()
        with self.lock:
            dup = self.db.execute("SELECT 1 FROM feedback WHERE chat_id=? AND user_id=? AND kind=? AND core=?",
                                  (str(chat_id), str(user_id), kind, core)).fetchone()
            if dup:
                return False
            self.db.execute(
                "INSERT INTO feedback (at, chat_id, user_id, user_name, kind, reason, core, compared)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (now.isoformat(), str(chat_id), str(user_id), user_name, kind, reason, core,
                 json.dumps(compared or [], ensure_ascii=False)))
            self.db.commit()
        log.info("오판 신고 (%s, %s): %s / 비교: %s", kind, reason or "-", core, compared or "-")
        return True

    def recent_feedback(self, days: float = 7, limit: int = 10, now: datetime | None = None,
                        chat_id=None) -> list[dict]:
        """최근 신고. chat_id를 주면 그 채팅에서 들어온 것만."""
        now = now or datetime.now().astimezone()
        where, args = "at >= ?", [(now - timedelta(days=days)).isoformat()]
        if chat_id is not None:
            where, args = where + " AND chat_id = ?", args + [str(chat_id)]
        with self.lock:
            rows = self.db.execute(
                "SELECT at, chat_id, user_name, kind, reason, core, compared FROM feedback WHERE " + where +
                " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(at=_dt(r[0]), chat_id=r[1], user_name=r[2], kind=r[3], reason=r[4], core=r[5],
                     compared=json.loads(r[6] or "[]")) for r in rows]

    def feedback_counts(self, days: float = 7, now: datetime | None = None, chat_id=None) -> dict[str, int]:
        now = now or datetime.now().astimezone()
        where, args = "at >= ?", [(now - timedelta(days=days)).isoformat()]
        if chat_id is not None:
            where, args = where + " AND chat_id = ?", args + [str(chat_id)]
        with self.lock:
            rows = self.db.execute("SELECT kind, COUNT(*) FROM feedback WHERE " + where + " GROUP BY kind",
                                   args).fetchall()
        return dict(rows)

    def examples(self, purpose: str, limit: int = 6, days: float = 30) -> list[str]:
        """AI 지시문에 넣을 최근 신고 사례.

        purpose="already_sent": 같은 소식인지 (중복 신고 → 같은 소식, '같은 소식'으로 거른 것의 놓침 신고 → 다른 소식)
            중복 신고의 짝은 제목이 겹칠 때만 쓴다 (comparable). 엉뚱한 짝은 AI 기준을 흐린다.
        purpose="new_info": 후속에 새 사실이 있는지 (후속 중복 신고 → 새 사실 없음, '새 사실 없음' 놓침 신고 → 있음)
        """
        since = (datetime.now().astimezone() - timedelta(days=days)).isoformat()
        with self.lock:
            rows = self.db.execute(
                "SELECT kind, reason, core, compared FROM feedback WHERE at >= ? ORDER BY id DESC LIMIT 200",
                (since,)).fetchall()
        out, seen = [], set()
        for kind, reason, core, compared in rows:
            prev = [c for c in json.loads(compared or "[]") if c]
            if not prev or core in seen:
                continue
            if purpose == "already_sent":
                if kind == "duplicate" and reason != "followup":
                    if not comparable(core, prev[0]):  # 상관없는 속보와 짝지어 저장된 예전 신고
                        continue
                    out.append(f"'{core}' 는 이미 보낸 '{prev[0]}' 와 같은 소식이었다 (번호를 답했어야 함)")
                elif kind == "missed" and reason == "duplicate":
                    out.append(f"'{core}' 는 이미 보낸 '{prev[0]}' 와 다른 소식이었다 (0을 답했어야 함)")
                else:
                    continue
            elif purpose == "new_info":
                if kind == "duplicate" and reason == "followup":
                    out.append(f"이미 보낸 '{' / '.join(prev[-3:])}' 뒤의 '{core}' 는 새 사실이 없었다 (false)")
                elif kind == "missed" and reason == "no_new_info":
                    out.append(f"이미 보낸 '{' / '.join(prev[-3:])}' 뒤의 '{core}' 는 새 사실이 있었다 (true)")
                else:
                    continue
            seen.add(core)
            if len(out) >= limit:
                break
        return out

    def prune(self, now: datetime | None = None, days: int = 7) -> None:
        """판단 기록은 7일만 둔다 (신고는 남긴다)."""
        now = now or datetime.now().astimezone()
        with self.lock:
            self.db.execute("DELETE FROM decisions WHERE at < ?", ((now - timedelta(days=days)).isoformat(),))
            self.db.commit()
