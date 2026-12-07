from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Article:
    """수집된 기사 한 건. 출처(source)는 항상 기사를 쓴 언론사이며, 포털 이름은 쓰지 않는다."""

    title: str
    source: str
    link: str
    published: datetime | None
    summary: str = ""
    priority: int = 9
    via: str = "rss"  # 수집 경로: rss / naver (출처 표기에는 쓰지 않음)
    collected_at: datetime = field(default_factory=lambda: datetime.now().astimezone())

    @property
    def key(self) -> str:
        """중복 판별용 키: 링크에서 추적용 쿼리를 뺀 값."""
        return normalize_link(self.link)


_TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "ref", "from", "input", "type=rss")


def normalize_link(link: str) -> str:
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

    parts = urlsplit(link.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith(_TRACKING_PREFIXES)]
    host = parts.netloc.lower().removeprefix("www.").removeprefix("m.")
    return urlunsplit(("https", host, parts.path.rstrip("/"), urlencode(query), ""))
