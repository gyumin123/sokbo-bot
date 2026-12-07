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

    def prune(self, days: int = 7) -> None:
        cutoff = (datetime.now().astimezone() - timedelta(days=days)).isoformat()
        self.db.execute("DELETE FROM articles WHERE collected_at < ?", (cutoff,))
        self.db.commit()
