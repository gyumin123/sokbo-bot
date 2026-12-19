"""이미 본 기사를 SQLite에 기록해 다시 처리하지 않게 한다."""

import sqlite3
from datetime import datetime, timedelta

from .models import Article

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
    key TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    link TEXT NOT NULL,
    published TEXT,
    summary TEXT,
    priority INTEGER,
    via TEXT,
    collected_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_collected ON articles(collected_at);
"""


class Store:
    def __init__(self, path: str = "sokbo.db"):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def add_new(self, articles: list[Article]) -> list[Article]:
        """처음 본 기사만 저장하고 돌려준다. 같은 배치 안의 중복도 걸러낸다."""
        new = []
        for a in articles:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO articles VALUES (?,?,?,?,?,?,?,?,?)",
                (a.key, a.title, a.source, a.link, a.published.isoformat() if a.published else None,
                 a.summary, a.priority, a.via, a.collected_at.isoformat()),
            )
            if cur.rowcount:
                new.append(a)
        self.db.commit()
        return new

    def is_empty(self) -> bool:
        """한 번도 수집한 적 없는 새 DB인지 (처음 설치했을 때만 기존 기사를 기록만 하고 넘긴다)."""
        return self.db.execute("SELECT 1 FROM articles LIMIT 1").fetchone() is None

    def unseen(self, articles: list[Article]) -> list[Article]:
        """아직 기록하지 않은 기사만 돌려준다 (저장하지 않는다). 같은 배치 안의 중복도 걸러낸다.
        발송까지 끝난 뒤 mark_seen 으로 기록해야, 중간에 오류가 나도 다음 주기에 다시 처리된다."""
        new, keys = [], set()
        for a in articles:
            k = a.key
            if k in keys or self.db.execute("SELECT 1 FROM articles WHERE key=?", (k,)).fetchone():
                continue
            keys.add(k)
            new.append(a)
        return new

    def mark_seen(self, articles: list[Article]) -> None:
        self.add_new(articles)

    def prune(self, days: int = 7) -> None:
        cutoff = (datetime.now().astimezone() - timedelta(days=days)).isoformat()
        self.db.execute("DELETE FROM articles WHERE collected_at < ?", (cutoff,))
        self.db.commit()
