"""환율·주식 시황 속보는 항목마다 하루 한 번, 오전에만 보낸다 (한국 시간).

- 항목: 코스피, 코스닥, 환율(원/달러), 엔화 환율, 뉴욕·일본·중국증시, 그 밖의 증시·주가
- 오전(feeds.json rules의 market_morning_hours, 기본 5시~12시)에 처음 나온 것만 보내고, 그 뒤로는 다음 날까지 보내지 않는다.
- 시황(지수·환율이 얼마나 움직였는지)만 해당한다. '환율조작국 지정', '코스피 상장사 압수수색' 같은 기사는 평소 규칙대로 보낸다.
보낸 기록은 sokbo.db(market_daily 표)에 두므로 봇이 다시 켜져도 이어진다.
"""

import re
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import guard

KST = ZoneInfo("Asia/Seoul")

_MOVE = re.compile(r"출발|개장|마감|마쳤|마쳐|마친|상승|하락|급등|급락|폭등|폭락|반등|반락|오른|올라|올랐|내린|내려|내렸|"
                   r"돌파|붕괴|회복|하회|상회|경신|최고치|최저치|신고가|강세|약세|강보합|약보합|보합|혼조|"
                   r"사이드카|서킷브레이커|거래 ?중단|[↑↓]")
_INDEX_LEVEL = re.compile(r"\d\s?(?:포인트|p\b|%|선|대)")
_WON_LEVEL = re.compile(r"\d\s?(?:원|엔)")
_LISTED = re.compile(r"(?:코스피|코스닥)\s?(?:상장|이전)")
_WON = re.compile(r"원[/·∙ㆍ\-]?\s?달러|달러[/·∙ㆍ\-]\s?원|달러당\s?[\d,.]+\s?원")
_YEN = re.compile(r"[엔円][/·∙ㆍ\-]?\s?달러|달러[/·∙ㆍ\-]\s?엔|달러당\s?[\d,.]+\s?엔|원[/·∙ㆍ\-]\s?엔|엔[/·∙ㆍ\-]\s?원|엔화|엔\s?환율")
_STOCKS = re.compile(r"증시|주가(?!\s?조작)|주식시장|시가총액|시총")
_TRADING = re.compile(r"외국인|기관|개미|매도|매수|투자심리|차익")

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_daily (
    day TEXT NOT NULL,
    item TEXT NOT NULL,
    core TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    PRIMARY KEY (day, item)
);
"""


def items(title: str) -> set[str]:
    """시황 기사면 어떤 항목인지, 아니면 빈 집합."""
    lead = re.split(r"…|\.{2,}|⋯", title, maxsplit=1)[0]
    # '탄핵안 가결…환율 1500원 돌파'처럼 다른 소식이 앞에 나온 기사는 시황이 아니다 (큰 속보를 놓치지 않게)
    if lead != title and not (_mentioned(lead) or _MOVE.search(lead) or _TRADING.search(lead)):
        return set()
    return _mentioned(title) if _is_move(title) else set()


def _is_move(title: str) -> bool:
    return bool(_MOVE.search(title)
                or _INDEX_LEVEL.search(title) and guard.markets(title)
                or _WON_LEVEL.search(title) and _currencies(title))


def _currencies(title: str) -> set[str]:
    out = set()
    if _YEN.search(title):
        out.add("엔화 환율")
    if _WON.search(title) or ("환율" in title and not out):
        out.add("환율")
    return out


def _mentioned(title: str) -> set[str]:
    stocks = guard.markets(_LISTED.sub("", title))
    if re.search(r"유가증권시장.*(?:사이드카|서킷)", title):
        stocks.add("코스피")
    home = stocks & {"코스피", "코스닥"}
    fx = _currencies(title)
    if home:       # '뉴욕증시 급락에 코스피 하락 출발'은 코스피 소식이다
        return home | (fx & {"환율"})
    if "환율" in fx:
        return {"환율"}
    if stocks or fx:
        return stocks | fx
    return {"증시·주가"} if _STOCKS.search(title) else set()


class MarketDaily:
    def __init__(self, db: sqlite3.Connection, hours: list[int]):
        self.db = db
        self.start, self.end = hours
        self.db.executescript(SCHEMA)

    def sent_today(self, now: datetime) -> dict[str, tuple[str, int]]:
        """오늘 이미 보낸 항목 → (보낸 제목, 사건 번호)."""
        rows = self.db.execute("SELECT item, core, event_id FROM market_daily WHERE day=?", (self._day(now),))
        return {r[0]: (r[1], r[2]) for r in rows}

    def is_morning(self, published: datetime, now: datetime) -> bool:
        """오늘 오전에 나온 기사를 오전 안에 보내는 것인지."""
        p, n = published.astimezone(KST), now.astimezone(KST)
        return p.date() == n.date() and all(self.start <= t.hour < self.end for t in (p, n))

    def mark(self, found: set[str], core: str, event_id: int, now: datetime) -> None:
        self.db.executemany("INSERT OR IGNORE INTO market_daily VALUES (?,?,?,?)",
                            [(self._day(now), i, core, event_id) for i in found])
        self.db.execute("DELETE FROM market_daily WHERE day < ?", (self._day(now - timedelta(days=7)),))
        self.db.commit()

    @staticmethod
    def _day(now: datetime) -> str:
        return now.astimezone(KST).date().isoformat()
