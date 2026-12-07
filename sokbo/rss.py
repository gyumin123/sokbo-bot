"""RSS/Atom 피드를 받아 Article 목록으로 바꾼다. 표준 라이브러리만 사용한다."""

import html
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

from .models import Article

KST = timezone(timedelta(hours=9))
USER_AGENT = "Mozilla/5.0 (compatible; sokbo-bot/0.1; +RSS reader)"
_TAG_RE = re.compile(r"<[^>]+>")


def fetch(url: str, timeout: float = 10.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def parse_date(text: str | None) -> datetime | None:
    """RFC 822(RSS), ISO 8601(Atom), '2026-12-07 16:30:00' 형식을 모두 받는다. 시간대가 없으면 KST로 본다."""
    if not text:
        return None
    text = text.strip()
    dt = None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        pass
    if dt is None:
        for candidate in (text.replace("Z", "+00:00"), text.replace(" ", "T", 1)):
            try:
                dt = datetime.fromisoformat(candidate)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def clean_text(text: str | None) -> str:
    if not text:
        return ""
    text = html.unescape(_TAG_RE.sub(" ", text))
    return re.sub(r"\s+", " ", text).strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(el: ET.Element, *names: str) -> str | None:
    for child in el:
        if _local(child.tag) in names:
            if _local(child.tag) == "link" and child.get("href"):
                return child.get("href")
            return child.text
    return None


def parse_feed(data: bytes, source: str, priority: int = 9, aggregator: bool = False) -> list[Article]:
    """aggregator=True(구글 뉴스 등 모음 피드)면 항목마다 <source url>로 언론사를 찾고,
    지침 목록에 없는 언론사는 버린다. 제목 끝의 " - 언론사" 꼬리도 뗀다."""
    from .naver import source_from_link  # 순환 import 방지

    root = ET.fromstring(data)
    items = [el for el in root.iter() if _local(el.tag) in ("item", "entry")]
    articles = []
    for item in items:
        title = clean_text(_child_text(item, "title"))
        link = (_child_text(item, "link", "guid") or "").strip()
        if not title or not link:
            continue
        published = parse_date(_child_text(item, "pubDate", "published", "updated", "date"))
        summary = clean_text(_child_text(item, "description", "summary", "content"))
        item_source, item_priority = source, priority
        if aggregator:
            src_el = next((c for c in item if _local(c.tag) == "source"), None)
            found = source_from_link(src_el.get("url", "")) if src_el is not None else None
            if not found:
                continue
            item_source, item_priority = found
            title = re.sub(r"\s+-\s+[^-]{1,20}$", "", title).strip()
            summary = ""  # 구글 뉴스 설명은 링크 HTML뿐이라 쓰지 않는다
        articles.append(
            Article(title=title, source=item_source, link=link, published=published,
                    summary=summary[:300], priority=item_priority, via="rss")
        )
    return articles


def collect_feed(feed: dict, timeout: float = 10.0) -> list[Article]:
    return parse_feed(fetch(feed["url"], timeout), feed["source"], feed.get("priority", 9),
                      aggregator=feed.get("aggregator", False))
