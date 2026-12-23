"""방해 금지 시간과 아침·저녁 요약 (텔레그램 채팅마다 따로 정한다).

- 방해 금지: room_prefs.json 의 quiet:tg:<채팅> = [시작 시, 끝 시] (예: [23, 7]).
  그 시간에는 [긴급]만 바로 보내고, 나머지는 모아 두었다가 끝나는 시각에 한 통으로 보낸다.
  모아 둔 속보는 sokbo.db(quiet_queue 표)에 두므로 봇이 다시 켜져도 사라지지 않는다.
- 요약: digest:tg:<채팅> (저장 안 했으면 .env SOKBO_DIGEST_HOURS, 기본 8,20). 빈 목록이면 끔.
  정한 시각에 지난 12시간 또는 정한 시간대 동안 이 채팅에 보낸 속보를 사건별 한 줄로 묶어 보낸다.
  설정 해석과 저장 형식은 summary.py.
- 재전송: 네트워크 끊김·텔레그램 서버 오류로 못 보낸 속보는 retry_queue 표에 두고 1분, 2분, 4분 … 간격으로
  다시 보낸다. 처음 실패하고 3시간이 지나면 버린다.
시각은 한국 시간(Asia/Seoul)으로 본다.
"""

import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .summary import HOURS_BACK

log = logging.getLogger("sokbo.delivery")

KST = ZoneInfo("Asia/Seoul")
QUIET_KEY = "quiet:"
DIGEST_KEY = "digest:"
DIGEST_HOURS_BACK = HOURS_BACK
OFF_WORDS = ("끄기", "끔", "꺼", "꺼줘", "해제", "off", "없음", "그만")

SCHEMA = """
CREATE TABLE IF NOT EXISTS quiet_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    at TEXT NOT NULL,
    line TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS digest_sent (
    chat_id TEXT NOT NULL,
    slot TEXT NOT NULL,
    PRIMARY KEY (chat_id, slot)
);
CREATE TABLE IF NOT EXISTS retry_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    first_at REAL NOT NULL,      -- 처음 실패한 때 (유닉스 초)
    next_at REAL NOT NULL,       -- 다음에 다시 보낼 때
    attempts INTEGER NOT NULL DEFAULT 1,
    text TEXT NOT NULL,
    markup TEXT,                 -- JSON (버튼)
    note TEXT                    -- JSON (보내지면 판단 기록에 남길 내용)
);
"""
RETRY_GIVE_UP = 3 * 3600   # 처음 실패하고 이만큼(초) 지나면 버린다 (지침: 3시간 지난 속보는 보내지 않음)
RETRY_MAX_WAIT = 1800      # 다시 보내는 간격은 1분, 2분, 4분 … 최대 30분


def kst(now: datetime | None = None) -> datetime:
    return (now or datetime.now().astimezone()).astimezone(KST)


# ---- 방해 금지 ---------------------------------------------------------------
def parse_quiet(arg: str) -> tuple[int, int] | None | str:
    """'23-07', '23~7', '23시 7시' → (23, 7). 끄는 말이면 "off", 모르면 None."""
    a = arg.strip().lower()
    if a in OFF_WORDS:
        return "off"
    nums = [int(n) for n in re.findall(r"\d{1,2}", a)]
    if len(nums) != 2 or not all(0 <= n <= 24 for n in nums) or nums[0] % 24 == nums[1] % 24:
        return None
    return nums[0] % 24, nums[1] % 24


def in_quiet(hours: list[int] | None, now: datetime | None = None) -> bool:
    if not hours or len(hours) != 2:
        return False
    h = kst(now).hour
    start, end = hours
    return start <= h < end if start < end else (h >= start or h < end)


def describe_quiet(hours: list[int] | None) -> str:
    if not hours:
        return "방해 금지 시간이 없어요. 예: /quiet 23-07 (밤 11시~아침 7시)"
    return (f"방해 금지 시간: {hours[0]}시~{hours[1]}시\n"
            "이때는 [긴급]만 바로 보내고, 나머지는 끝나는 시각에 모아서 보내요. 끄려면 /quiet 끄기")


# ---- 요약 -------------------------------------------------------------------
def default_digest_hours() -> list[int]:
    raw = os.environ.get("SOKBO_DIGEST_HOURS", "8,20")
    return sorted({int(n) % 24 for n in re.findall(r"\d{1,2}", raw)})


class Delivery:
    """방해 금지 대기열과 요약 발송 기록 (sokbo.db). 수집 루프와 답장 스레드가 함께 쓴다."""

    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)

    def queue(self, chat_id, line: str, now: datetime | None = None) -> None:
        with self.lock:
            self.db.execute("INSERT INTO quiet_queue (chat_id, at, line) VALUES (?,?,?)",
                            (str(chat_id), kst(now).isoformat(), line))
            self.db.commit()

    def queued_chats(self) -> list[str]:
        with self.lock:
            return [r[0] for r in self.db.execute("SELECT DISTINCT chat_id FROM quiet_queue")]

    def take(self, chat_id) -> list[str]:
        """모아 둔 속보를 꺼내고 지운다."""
        with self.lock:
            rows = self.db.execute("SELECT id, line FROM quiet_queue WHERE chat_id=? ORDER BY id",
                                   (str(chat_id),)).fetchall()
            if rows:
                self.db.execute("DELETE FROM quiet_queue WHERE chat_id=? AND id<=?", (str(chat_id), rows[-1][0]))
                self.db.commit()
        return [r[1] for r in rows]

    def move_chat(self, old: str, new: str) -> None:
        with self.lock:
            self.db.execute("UPDATE quiet_queue SET chat_id=? WHERE chat_id=?", (new, old))
            self.db.execute("UPDATE OR IGNORE digest_sent SET chat_id=? WHERE chat_id=?", (new, old))
            self.db.execute("UPDATE retry_queue SET chat_id=? WHERE chat_id=?", (new, old))
            self.db.commit()

    def peek(self, chat_id) -> list[tuple[int, str]]:
        """모아 둔 속보 (id, 한 건). 지우지 않는다: 보낸 뒤 drop_upto 로 지운다."""
        with self.lock:
            return self.db.execute("SELECT id, line FROM quiet_queue WHERE chat_id=? ORDER BY id",
                                   (str(chat_id),)).fetchall()

    def drop_upto(self, chat_id, last_id: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM quiet_queue WHERE chat_id=? AND id<=?", (str(chat_id), last_id))
            self.db.commit()

    # ---- 실패한 발송 다시 보내기 ----------------------------------------------
    def add_retry(self, chat_id, text: str, markup: dict | None = None, note: dict | None = None,
                  now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.lock:
            self.db.execute("INSERT INTO retry_queue (chat_id, first_at, next_at, attempts, text, markup, note)"
                            " VALUES (?,?,?,1,?,?,?)",
                            (str(chat_id), now, now + 60, text, json.dumps(markup) if markup else None,
                             json.dumps(note, ensure_ascii=False) if note else None))
            self.db.commit()

    def due_retries(self, now: float | None = None) -> list[dict]:
        """다시 보낼 때가 된 건 (오래된 것부터). 너무 오래된 건은 지우고 돌려주지 않는다."""
        now = time.time() if now is None else now
        with self.lock:
            stale = self.db.execute("SELECT chat_id, text FROM retry_queue WHERE first_at < ?",
                                    (now - RETRY_GIVE_UP,)).fetchall()
            if stale:
                self.db.execute("DELETE FROM retry_queue WHERE first_at < ?", (now - RETRY_GIVE_UP,))
                self.db.commit()
            rows = self.db.execute("SELECT id, chat_id, attempts, text, markup, note FROM retry_queue"
                                   " WHERE next_at <= ? ORDER BY id", (now,)).fetchall()
        for chat_id, text in stale:
            log.error("텔레그램 재전송 포기 (%d시간 넘게 실패, 채팅 %s): %s",
                      RETRY_GIVE_UP // 3600, chat_id, text.split("\n", 1)[0][:80])
        return [dict(id=r[0], chat_id=r[1], attempts=r[2], text=r[3], markup=json.loads(r[4]) if r[4] else None,
                     note=json.loads(r[5]) if r[5] else None) for r in rows]

    def retry_done(self, retry_id: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM retry_queue WHERE id=?", (retry_id,))
            self.db.commit()

    def retry_later(self, retry_id: int, attempts: int, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.lock:
            self.db.execute("UPDATE retry_queue SET attempts=?, next_at=? WHERE id=?",
                            (attempts + 1, now + min(60 * 2 ** attempts, RETRY_MAX_WAIT), retry_id))
            self.db.commit()

    def mark_digest(self, chat_id, slot: str) -> bool:
        """이 시각 요약을 처음 보내는 거면 True (같은 시각에 두 번 보내지 않게)."""
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO digest_sent VALUES (?, ?)", (str(chat_id), slot))
            self.db.commit()
            return cur.rowcount == 1


def queue_line(msg) -> str:
    """방해 금지 동안 모아 둘 한 건 (나중에 한 통으로 합친다)."""
    src = msg.source + (f" 외 {msg.others}곳" if msg.others else "")
    return f"{msg.label} {msg.core}\n  {src} · {msg.published.astimezone(KST):%H:%M} · {msg.link}"


def chunk_rows(header: str, rows: list[tuple[int, str]], limit: int = 4000) -> list[tuple[str, int]]:
    """chunk 와 같이 나누되, 한 통마다 그 안의 마지막 건 id를 함께 (보낸 만큼만 대기열에서 지우려고)."""
    out, cur, last = [], header, None
    for rid, it in rows:
        if len(cur) + len(it) + 2 > limit and cur != header:
            out.append((cur, last))
            cur = "(이어서)"
        cur += "\n\n" + it
        last = rid
    if last is not None:
        out.append((cur, last))
    return out


def chunk(header: str, items: list[str], limit: int = 4000) -> list[str]:
    """텔레그램 한 통 길이(4096자)를 넘지 않게 나눈다."""
    out, cur = [], header
    for it in items:
        if len(cur) + len(it) + 2 > limit and cur != header:
            out.append(cur)
            cur = "(이어서)"
        cur += "\n\n" + it
    out.append(cur)
    return out


_OUTBOX_HEAD = re.compile(r"^=== (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \((\w+)[^)]*\)\s*$", re.M)

GROUP_PROMPT = (
    "번호가 붙은 뉴스 속보 제목 목록이 주어진다. 같은 사건·같은 발표·같은 회담·같은 브리핑에서 나온 소식끼리 묶어라. "
    "주제만 비슷한 다른 사건은 묶지 마라. 모든 번호가 정확히 한 묶음에 들어가야 한다. "
    '반드시 JSON 한 줄로만 답하라: {"groups": [[1, 3], [2], [4, 5]]}'
)


def outbox_rows(path, since: datetime, until: datetime | None = None) -> list[tuple]:
    """outbox.log(모든 채널 공통 발송 기록)에서 since~until 사이 발송분을
    (event_id, core, source, published, detail, link) 꼴로. 판단 기록이 생기기 전(업데이트 전) 발송분을 채우는 데 쓴다."""
    try:
        with open(path, encoding="utf-8") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            text = f.read()
    except (OSError, TypeError):
        return []
    heads = list(_OUTBOX_HEAD.finditer(text))
    rows, cores = [], []
    for i, h in enumerate(heads):
        at = datetime.strptime(h.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        if at < since or (until and at >= until):
            continue
        body = text[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)].strip().splitlines()
        if not body:
            continue
        m = re.match(r"^(\[[^\]]+\])\s*(.*)$", body[0])
        label, core = (m.group(1), m.group(2)) if m else ("[속보]", body[0])
        fields = dict(re.match(r"^- (출처|시각|링크): (.*)$", ln).groups() for ln in body[1:]
                      if re.match(r"^- (출처|시각|링크): ", ln))
        source = re.sub(r" 외 \d+곳$", "", fields.get("출처", ""))
        try:
            published = datetime.strptime(fields.get("시각", ""), "%Y-%m-%d %H:%M").replace(tzinfo=KST).isoformat()
        except ValueError:
            published = None
        event = 0
        if h.group(2) != "breaking" and cores:  # 후속·정정은 가장 비슷한 앞 속보에 붙인다
            from .events import similarity
            best = max(range(len(cores)), key=lambda j: similarity(core, cores[j]))
            if similarity(core, cores[best]) >= 0.2:
                event = -(best + 1)
        if not event:
            cores.append(core)
            event = -len(cores)
        rows.append((event, core, source, published, label, fields.get("링크", "")))
    return rows


def _head_key(core: str) -> str:
    """제목 앞 다섯 글자 (띄어쓰기·문장부호 뺌). '靑, 한미회담 후 "…"' 같은 같은 브리핑 묶기용."""
    return re.sub(r"[^0-9A-Za-z가-힣一-鿿]", "", core)[:5]


def group_topics(items: list[dict], llm=None) -> list[list[int]]:
    """같은 소식 묶음(번호 목록들). AI가 있으면 AI가, 없거나 실패하면 제목 앞부분·유사도로 묶는다."""
    n = len(items)
    if llm is not None and n > 1:
        lines = "\n".join(f"{i + 1}: {it['core']}" for i, it in enumerate(items))
        out = llm.chat(GROUP_PROMPT, lines, max_tokens=800)
        try:
            groups = json.loads(out[out.index("{"):out.rindex("}") + 1])["groups"]
            flat = sorted(int(x) for g in groups for x in g)
            if flat == list(range(1, n + 1)):
                return [[int(x) - 1 for x in g] for g in groups if g]
        except (TypeError, ValueError, KeyError, AttributeError, json.JSONDecodeError):
            pass
    from .events import similarity
    groups: list[list[int]] = []
    for i, it in enumerate(items):
        key = _head_key(it["core"])
        for g in groups:
            first = items[g[0]]["core"]
            if (len(key) == 5 and key == _head_key(first)) or similarity(it["core"], first) >= 0.3:
                g.append(i)
                break
        else:
            groups.append([i])
    return groups


def chunk_lines(text: str, limit: int = 4000) -> list[str]:
    """줄 단위로 나눠 한 통 길이를 넘지 않게 (HTML 태그가 줄 중간에서 끊기지 않게)."""
    out, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = "(이어서)"
        cur = f"{cur}\n{line}" if cur else line
    out.append(cur)
    return out


def describe_span(start: datetime, end: datetime) -> str:
    start, end = kst(start), kst(end)
    return f"{start:%m/%d %H:%M}~" + (f"{end:%H:%M}" if start.date() == end.date() else f"{end:%m/%d %H:%M}")


def build_digest(journal, chat_id, now: datetime | None = None, hours: float = DIGEST_HOURS_BACK,
                 outbox=None, llm=None, on_demand: bool = False,
                 span: tuple[datetime, datetime] | None = None) -> str | None:
    """이 채팅에 지난 hours시간(span을 주면 그 [시작, 끝) 시간대) 동안 보낸 속보를 소식 묶음별 한 줄로
    (텔레그램 HTML: 제목을 누르면 기사). 없으면 None.
    판단 기록이 시작되기 전 구간은 outbox.log로 채운다 (그 부분은 채팅별 분야·제외 설정과 다를 수 있음)."""
    now = kst(now)
    start, end = span or (now - timedelta(hours=hours), None)
    with journal.lock:
        found = journal.db.execute(
            "SELECT event_id, core, source, published, detail, link, at FROM decisions"
            " WHERE chat_id=? AND verdict='sent' AND at >= ? ORDER BY id",
            (str(chat_id), (start - timedelta(days=1)).isoformat())).fetchall()
        first = journal.db.execute("SELECT MIN(at) FROM decisions WHERE chat_id != ''").fetchone()[0]
    # 기록의 at은 서버 시간대로 적혀 있어 글자로 비교하면 어긋나므로, 하루 넉넉히 읽고 시각으로 다시 거른다
    rows = [r[:6] for r in found
            if (at := datetime.fromisoformat(r[6])) >= start and (end is None or at < end)]
    old = []
    if outbox:
        began = datetime.fromisoformat(first) if first else now
        if end is not None:
            began = min(began, end)
        if began > start:
            old = outbox_rows(outbox, start, began)
    rows = old + list(rows)
    if not rows:
        return None
    events: dict = {}
    for event_id, core, source, published, detail, link in rows:
        key = event_id or core
        e = events.setdefault(key, {"core": core, "source": source, "published": published,
                                    "label": detail, "link": link, "more": 0})
        if e["core"] != core:
            e["more"] += 1
    items = list(events.values())
    lines = []
    for g in group_topics(items, llm):
        rep = items[g[0]]
        others = len(g) - 1 + sum(items[i]["more"] for i in g)
        t = datetime.fromisoformat(rep["published"]).astimezone(KST) if rep["published"] else None
        star = "⭐ " if any("관심" in (items[i]["label"] or "") for i in g) else ""
        title = html.escape(rep["core"])
        if rep["link"].startswith(("https://", "http://")):
            title = f'<a href="{html.escape(rep["link"], quote=True)}">{title}</a>'
        line = f"• {star}{title}" + (f" ({html.escape(rep['source'])} {t:%H:%M})" if t else "")
        if others:
            line += f" 외 {others}건"
        lines.append(line)
    if on_demand:
        name = "지금까지 속보 요약"
    else:
        name = ("새벽" if now.hour < 4 else "아침" if now.hour < 12 else "낮" if now.hour < 17 else "저녁") + " 속보 요약"
    period = f"{now:%m/%d %H:%M} 기준 지난 {hours:g}시간"
    if span:
        name, period = "속보 요약", describe_span(*span)
    head = f"🗞 <b>{name}</b> ({period}, 소식 {len(lines)}개 · 속보 {len(rows)}건)"
    tail = ["", "(업데이트 전 발송분은 공통 발송 기록으로 채워 이 채팅 설정과 다를 수 있어요)"] if old else []
    return "\n".join([head, ""] + lines + tail)
