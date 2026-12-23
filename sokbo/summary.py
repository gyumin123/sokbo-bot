"""속보 요약 설정: "매일 9시부터 18시까지 속보기사 18시에 요약해줘" 같은 말과 /summary 인자를 해석한다.

저장: room_prefs.json 의 digest:tg:<채팅> = [항목 …]. 항목은 두 가지다.
- 정수 8           : 매일 8시에 지난 12시간 (예전부터 쓰던 형식, 기본값 8·20)
- [540, 1080, 1080]: 매일 [시작, 끝, 보낼 시각] (자정부터 센 분). 시작=끝이면 24시간
시각은 모두 한국 시간이다.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

DAY = 1440
HOURS_BACK = 12
ITEM_MAX = 10          # 채팅 하나에 둘 요약 수
HOURS_MAX = 48         # '최근 N시간'의 최대
DUE_MINUTES = 60       # 봇이 잠시 꺼져 있었어도 정한 시각에서 이만큼 안이면 보낸다

USAGE = ("예)\n"
         "/summary 9-18 → 9시~18시 속보를 지금 요약\n"
         "/summary 9-18 18 → 매일 9시~18시 속보를 18시에 요약\n"
         "/summary 매일 9시부터 18시까지 속보기사 18시에 요약해줘\n"
         "/summary 3시간 → 최근 3시간 요약 · /summary 지금 → 최근 12시간 요약\n"
         "/summary 8 20 → 매일 8시·20시에 지난 12시간 요약 · /summary 끄기")

_MARK = r"오전|오후|아침|저녁|새벽|낮|밤"
_TIME = (r"(?:(?P<word>정오|자정)"
         rf"|(?P<mark>{_MARK})?\s*(?<!\d)(?P<h>\d{{1,2}})(?!\d)"
         r"(?::(?P<cm>[0-5]\d)(?!\d)|\s*(?P<si>시)(?!간)(?:\s*(?P<m>[0-5]?\d)\s*분|\s*(?P<half>반))?)?)")
_TIME_RE = re.compile(_TIME)
_JOIN_RE = re.compile(r"\s*(?:부터|에서|~|∼|〜|–|-)\s*")
_HOURS_RE = re.compile(r"(?<!\d)(\d{1,3})\s*시간")
_OFF_RE = re.compile(r"끄|꺼|끔|그만|필요\s*없|해제|취소|지워|삭제|없애|\boff\b", re.I)
_PLAIN_RE = re.compile(rf"{_MARK}|매일|오늘|어제|요약|부터|에서|까지|시|분|반|에|summary|[\d\s:,~∼〜–\-]", re.I)
_WEEKDAY_RE = re.compile(r"평일|주말|매주|격일|[월화수목금토일]요일")


@dataclass
class Request:
    """kind: show(지금 설정) | now(바로 요약) | add(시간대 요약 등록) | times(지난 12시간 요약 시각) | off | error"""
    kind: str
    ranges: list = field(default_factory=list)   # now: [시작, 끝 또는 None(지금까지)], add·off: [시작, 끝, 보낼 시각]
    times: list = field(default_factory=list)    # times·off: 분 목록
    hours: float = HOURS_BACK                    # now에서 시간대가 없을 때
    yesterday: bool = False
    note: str = ""


def _minutes(m: re.Match, prev_pm: int | None) -> tuple[int, int | None] | None:
    """시각 하나 → (분, 이어지는 시각이 따를 오후 시각). 앞에서 '오후 1시'라 했으면 뒤의 '6시'도 오후로 본다."""
    if m.group("word"):
        return (720 if m.group("word") == "정오" else 0), None
    h, mark = int(m.group("h")), m.group("mark")
    minute = int(m.group("cm") or m.group("m") or (30 if m.group("half") else 0))
    if h > 24 or (h == 24 and minute):
        return None
    pm = None
    if mark and h <= 12:
        if mark in ("오전", "아침", "새벽"):
            h %= 12
        elif mark == "오후":
            h = h % 12 + 12
        elif mark == "저녁":
            h = 0 if h == 12 else h + 12
        elif mark == "낮":
            h = h + 12 if h <= 6 else h
        else:  # 밤 12시=자정, 밤 1시=새벽 1시, 밤 11시=23시
            h = h % 12 if h == 12 or h <= 5 else h + 12
        pm = h if h >= 12 else None
    elif not mark and prev_pm is not None and h < 12 and h >= prev_pm - 12:
        h += 12
        pm = h
    return (h % 24) * 60 + minute, pm


def parse(text: str) -> Request:
    t = " ".join(text.split())
    if not t:
        return Request("show")
    off = bool(_OFF_RE.search(t))
    if _WEEKDAY_RE.search(t) and not off:
        return Request("error", note="요일은 아직 정할 수 없고 매일 같은 시각으로만 등록할 수 있어요.")
    hours_m = _HOURS_RE.search(t)
    plain = not _PLAIN_RE.sub("", t) and not hours_m   # 숫자만 쓴 '9-18 18' 꼴이면 '시'가 없어도 시각으로 본다

    tokens = []   # (시작 위치, 끝 위치, 분, 표시가 붙었는지)
    prev_pm = None
    for m in _TIME_RE.finditer(t):
        joined = bool(re.match(r"\s*[~∼〜–-]\s*\d", t[m.end():]) or re.search(r"\d\s*[~∼〜–-]\s*$|시\s*[~∼〜–-]\s*$",
                                                                             t[:m.start()]))
        if m.group("h") and not (m.group("si") or m.group("cm") or m.group("mark") or plain or joined):
            continue   # '속보 3건', '8일' 같은 숫자
        if m.group("h") and re.match(r"\s*시간", t[m.end():]):
            continue   # '3시간'
        v = _minutes(m, prev_pm)
        if v is None:
            return Request("error", note="시각은 0시부터 24시까지로 적어 주세요.")
        minute, prev_pm = v
        tokens.append((m.start(), m.end(), minute, bool(m.group("mark") or m.group("word"))))

    ranges, times, wrapped, i = [], [], False, 0
    while i < len(tokens):
        _, end, a, _ = tokens[i]
        if i + 1 < len(tokens):
            b_start, _, b, marked = tokens[i + 1]
            if _JOIN_RE.fullmatch(t[end:b_start]):
                ranges.append((a, b))
                wrapped = b < a < 720 and 0 < b and not marked
                i += 2
                continue
        if re.match(r"\s*(부터|~)\s*(지금|현재)", t[end:]):
            ranges.append((a, None))
        else:
            times.append(a)
        i += 1
    times = list(dict.fromkeys(times))
    if len(ranges) > 1:
        return Request("error", note="시간대는 한 번에 하나씩 적어 주세요.")
    if re.search(r"\d\s*(시|분)?\s*부터", t) and not ranges:
        return Request("error", note="언제까지의 속보인지도 적어 주세요.")

    if off:
        if ranges and ranges[0][1] is not None:
            return Request("off", ranges=[(*ranges[0], at) for at in times] or [(*ranges[0], None)])
        return Request("off", times=times)
    daily = "매일" in t or "날마다" in t
    if ranges:
        a, b = ranges[0]
        if b is None:
            if daily or times:
                return Request("error", note="매일 받을 시간대는 끝 시각까지 적어 주세요.")
            return Request("now", ranges=[(a, None)], yesterday="어제" in t)
        if times or daily:
            hint = ("끝이 오후라면 '오후 " + clock(b) + "'처럼 적어 주세요.") if wrapped else ""
            return Request("add", ranges=[(a, b, at) for at in times or [b]], note=hint)
        return Request("now", ranges=[(a, b)], yesterday="어제" in t)
    if hours_m:
        n = int(hours_m.group(1))
        if not 1 <= n <= HOURS_MAX:
            return Request("error", note=f"몇 시간 전까지 볼지는 1~{HOURS_MAX}시간으로 적어 주세요.")
        if times:   # '매일 18시에 지난 9시간 요약해줘'
            if n > 24:
                return Request("error", note="매일 받는 요약은 24시간까지 정할 수 있어요.")
            return Request("add", ranges=[((at - n * 60) % DAY, at, at) for at in times])
        if daily:
            return Request("error", note="몇 시에 요약해 드릴지도 적어 주세요.")
        return Request("now", hours=n)
    if times:
        return Request("times", times=sorted(times))
    if daily:
        return Request("error", note="몇 시부터 몇 시까지의 속보를 몇 시에 요약할지 적어 주세요.")
    if re.search(r"지금|now|보기|해|보여|줘|알려", t, re.I):
        return Request("now")
    return Request("show") if t in ("요약", "목록", "설정") else Request("error", note="요약할 시간을 알아듣지 못했어요.")


# ---- 저장한 항목 다루기 ---------------------------------------------------------
def make_items(req: Request) -> list:
    """times·add 요청 → 저장할 항목들. 8시처럼 딱 떨어지는 시각은 예전 형식(정수)으로 둔다."""
    if req.kind == "add":
        return [list(r) for r in req.ranges]
    return [m // 60 if m % 60 == 0 else [(m - HOURS_BACK * 60) % DAY, m, m] for m in req.times]


def item_key(item) -> str:
    return str(item) if isinstance(item, int) else "-".join(str(n) for n in item)


def send_minute(item) -> int:
    return item * 60 if isinstance(item, int) else item[2]


def sort_items(items: list) -> list:
    out = []
    for it in items:
        if it not in out:
            out.append(it)
    return sorted(out, key=lambda it: (send_minute(it), item_key(it)))


def _latest(now: datetime, minute: int) -> datetime:
    """now 이전(같은 시각 포함)에서 가장 가까운 그 시각."""
    d = now.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)
    return d if d <= now else d - timedelta(days=1)


def _length(a: int, b: int) -> timedelta:
    return timedelta(minutes=(b - a) % DAY or DAY)


def window(item, at: datetime) -> tuple[datetime, datetime]:
    """보낼 시각이 at일 때 요약할 [시작, 끝). 보낼 시각에 이미 끝난 가장 최근 시간대."""
    if isinstance(item, int):
        return at - timedelta(hours=HOURS_BACK), at
    end = _latest(at, item[1])
    return end - _length(item[0], item[1]), end


def due(item, now: datetime) -> datetime | None:
    """지금 보낼 때가 된 항목이면 그 보낼 시각."""
    at = _latest(now, send_minute(item))
    return at if now - at < timedelta(minutes=DUE_MINUTES) else None


def slot(item, at: datetime) -> str:
    """같은 요약을 두 번 보내지 않게 남기는 표시 (정수 항목은 예전 버전과 같은 모양)."""
    return f"{at:%Y-%m-%d %H}" if isinstance(item, int) else f"{at:%Y-%m-%d} {item_key(item)}"


def now_window(a: int, b: int | None, now: datetime, yesterday: bool = False) -> tuple[datetime, datetime]:
    """바로 요약할 시간대. 진행 중이면 지금까지, 아직 시작 전이면 어제 것."""
    if yesterday:
        start = (now - timedelta(days=1)).replace(hour=a // 60, minute=a % 60, second=0, microsecond=0)
    else:
        start = _latest(now, a)
    return start, now if b is None else min(now, start + _length(a, b))


def clock(minute: int) -> str:
    return f"{minute // 60}시" + (f" {minute % 60}분" if minute % 60 else "")


def describe_item(item) -> str:
    if isinstance(item, int):
        return f"매일 {item}시에 지난 {HOURS_BACK}시간 속보"
    noon = datetime(2000, 1, 10)
    at = noon + timedelta(minutes=item[2])
    start, end = window(item, at)
    names = {0: "당일", 1: "전날", 2: "이틀 전"}
    s_day, e_day = names[(at.date() - start.date()).days], names[(at.date() - end.date()).days]
    e_clock = clock(item[1])
    if item[1] == 0:   # 자정에 끝나면 그 전날의 24시로 적는다
        e_day, e_clock = names[(at.date() - end.date()).days + 1], "24시"
    s = ("" if s_day == e_day == "당일" else s_day + " ") + clock(item[0])
    e = ("" if s_day == e_day else e_day + " ") + e_clock
    return f"매일 {clock(item[2])}에 {s}~{e} 속보"


def describe(items: list) -> str:
    if not items:
        return "등록된 요약이 없어요.\n" + USAGE
    return ("받는 속보 요약이에요. 아래 버튼을 누르면 그 요약을 꺼요.\n"
            + "\n".join("• " + describe_item(it) for it in items)
            + "\n\n더 넣으려면 \"매일 9시부터 18시까지 속보기사 18시에 요약해줘\"처럼 적어 주세요. "
              "그룹에서는 이 메시지에 답장으로 적으면 돼요.\n" + USAGE)


def keyboard(items: list) -> dict | None:
    if not items:
        return None
    return {"inline_keyboard": [[{"text": "❌ " + describe_item(it).removeprefix("매일 "),
                                  "callback_data": "unsum:" + item_key(it)}] for it in items]}
