"""방해 금지 시간과 아침·저녁 요약 (텔레그램 채팅마다 따로 정한다).

- 방해 금지: room_prefs.json 의 quiet:tg:<채팅> = [시작 시, 끝 시] (예: [23, 7]).
  그 시간에는 [긴급]만 바로 보내고, 나머지는 모아 두었다가 끝나는 시각에 한 통으로 보낸다.
  모아 둔 속보는 sokbo.db(quiet_queue 표)에 두므로 봇이 다시 켜져도 사라지지 않는다.
- 요약: digest:tg:<채팅> = [시, 시 …] (저장 안 했으면 .env SOKBO_DIGEST_HOURS, 기본 8,20).
  빈 목록이면 끔. 정한 시각에 지난 12시간 동안 이 채팅에 보낸 속보를 사건별 한 줄로 묶어 보낸다.
시각은 한국 시간(Asia/Seoul)으로 본다.
"""

import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
QUIET_KEY = "quiet:"
DIGEST_KEY = "digest:"
DIGEST_HOURS_BACK = 12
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
"""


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


def parse_digest(arg: str) -> list[int] | None:
    """'8 20' → [8, 20], 끄는 말 → [], 모르면 None."""
    a = arg.strip().lower()
    if a in OFF_WORDS:
        return []
    nums = re.findall(r"\d{1,2}", a)
    if not nums or len(nums) > 6 or any(int(n) > 24 for n in nums):
        return None
    return sorted({int(n) % 24 for n in nums})


def describe_digest(hours: list[int]) -> str:
    if not hours:
        return "아침·저녁 요약이 꺼져 있어요. 켜려면 /digest 8 20"
    return (f"요약 시각: {', '.join(f'{h}시' for h in hours)}\n"
            f"그 시각에 지난 {DIGEST_HOURS_BACK}시간 동안 보낸 속보를 사건별 한 줄로 모아 보내요.\n"
            "바꾸기: /digest 7 21 · 끄기: /digest 끄기 · 지금 보기: /digest 지금")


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


def outbox_rows(path, since: datetime, until: datetime | None = None) -> list[tuple]:
    """outbox.log(모든 채널 공통 발송 기록)에서 since~until 사이 발송분을
    (event_id, core, source, published, detail) 꼴로. 판단 기록이 생기기 전(업데이트 전) 발송분을 채우는 데 쓴다."""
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
        fields = dict(re.match(r"^- (출처|시각): (.*)$", ln).groups() for ln in body[1:]
                      if re.match(r"^- (출처|시각): ", ln))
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
        rows.append((event, core, source, published, label))
    return rows


def build_digest(journal, chat_id, now: datetime | None = None, hours: float = DIGEST_HOURS_BACK,
                 outbox=None) -> str | None:
    """이 채팅에 지난 hours시간 동안 보낸 속보를 사건별 한 줄로. 없으면 None.
    판단 기록이 시작되기 전 구간은 outbox.log로 채운다 (그 부분은 채팅별 분야·제외 설정과 다를 수 있음)."""
    now = kst(now)
    start = now - timedelta(hours=hours)
    with journal.lock:
        rows = journal.db.execute(
            "SELECT event_id, core, source, published, detail FROM decisions"
            " WHERE chat_id=? AND verdict='sent' AND at >= ? ORDER BY id", (str(chat_id), start.isoformat())).fetchall()
        first = journal.db.execute("SELECT MIN(at) FROM decisions WHERE chat_id != ''").fetchone()[0]
    old = []
    if outbox:
        began = datetime.fromisoformat(first) if first else now
        if began > start:
            old = outbox_rows(outbox, start, began)
    rows = old + list(rows)
    if not rows:
        return None
    events: dict = {}
    for event_id, core, source, published, detail in rows:
        key = event_id or core
        e = events.setdefault(key, {"core": core, "source": source, "published": published,
                                    "label": detail, "more": []})
        if e["core"] != core:
            e["more"].append(core)
    lines = []
    for e in events.values():
        t = datetime.fromisoformat(e["published"]).astimezone(KST) if e["published"] else None
        star = "⭐ " if "관심" in (e["label"] or "") else ""
        line = f"• {star}{e['core']} ({e['source']} {t:%H:%M})" if t else f"• {star}{e['core']}"
        if e["more"]:
            line += f"\n   └ 후속 {len(e['more'])}건: {e['more'][-1]}"
        lines.append(line)
    when = "아침" if now.hour < 12 else "저녁"
    head = f"🗞 {when} 속보 요약 ({now:%m/%d %H:%M} 기준 지난 {hours:g}시간, {len(lines)}건)"
    tail = ["", "(업데이트 전 발송분은 공통 발송 기록으로 채워 이 채팅 설정과 다를 수 있어요)"] if old else []
    return "\n".join([head, ""] + lines + tail)
