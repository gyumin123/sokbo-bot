"""네이버 뉴스 검색 API(네이버 클라우드 NAVER API HUB)로 RSS에 없는 언론사의 속보를 보충한다.
하루 호출 한도는 25,000회이며 같은 키를 쓰는 다른 서비스와 한도를 나눠 쓴다.

네이버는 수집 경로일 뿐이므로 출처는 원문 링크(originallink)의 도메인으로 언론사를 찾아 표기한다.
환경변수 NAVER_CLIENT_ID, NAVER_CLIENT_SECRET 이 없으면 아무것도 하지 않는다.
"""

import json
import os
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

from .models import Article
from .rss import clean_text, parse_date

API_URL = "https://naverapihub.apigw.ntruss.com/search/v1/news"

# 도메인 → (언론사, 우선순위). 지침 2장 기준.
DOMAIN_SOURCES = {
    "yna.co.kr": ("연합뉴스", 1), "newsis.com": ("뉴시스", 1), "news1.kr": ("뉴스1", 1),
    "yonhapnewstv.co.kr": ("연합뉴스TV", 2), "ytn.co.kr": ("YTN", 2), "kbs.co.kr": ("KBS", 2),
    "imbc.com": ("MBC", 2), "sbs.co.kr": ("SBS", 2), "jtbc.co.kr": ("JTBC", 2),
    "mbn.co.kr": ("MBN", 2), "ichannela.com": ("채널A", 2), "tvchosun.com": ("TV조선", 2),
    "chosun.com": ("조선일보", 3), "joongang.co.kr": ("중앙일보", 3), "donga.com": ("동아일보", 3),
    "hani.co.kr": ("한겨레", 3), "khan.co.kr": ("경향신문", 3), "hankookilbo.com": ("한국일보", 3),
    "seoul.co.kr": ("서울신문", 3), "kmib.co.kr": ("국민일보", 3), "segye.com": ("세계일보", 3),
    "munhwa.com": ("문화일보", 3),
    "mk.co.kr": ("매일경제", 4), "hankyung.com": ("한국경제", 4), "mt.co.kr": ("머니투데이", 4),
    "sedaily.com": ("서울경제", 4), "asiae.co.kr": ("아시아경제", 4), "heraldcorp.com": ("헤럴드경제", 4),
    "fnnews.com": ("파이낸셜뉴스", 4), "edaily.co.kr": ("이데일리", 4), "ajunews.com": ("아주경제", 4),
    "newspim.com": ("뉴스핌", 4), "einfomax.co.kr": ("연합인포맥스", 4),
    "nocutnews.co.kr": ("노컷뉴스", 5), "ohmynews.com": ("오마이뉴스", 5), "dailian.co.kr": ("데일리안", 5),
    "moneys.co.kr": ("머니S", 5), "tf.co.kr": ("더팩트", 5),
}


def source_from_link(link: str) -> tuple[str, int] | None:
    host = urlsplit(link).netloc.lower()
    for domain, info in DOMAIN_SOURCES.items():
        if host == domain or host.endswith("." + domain):
            return info
    return None


def parse_response(data: dict) -> list[Article]:
    articles = []
    for item in data.get("items", []):
        link = item.get("originallink") or item.get("link") or ""
        found = source_from_link(link)
        if not found:
            continue  # 언론사를 알 수 없으면 포털 이름을 출처로 쓰지 않기 위해 버린다.
        source, priority = found
        articles.append(Article(
            title=clean_text(item.get("title")), source=source, link=link,
            published=parse_date(item.get("pubDate")), summary=clean_text(item.get("description"))[:300],
            priority=priority, via="naver",
        ))
    return articles


def search(query: str, display: int = 50, timeout: float = 10.0) -> list[Article]:
    cid, secret = os.environ.get("NAVER_CLIENT_ID"), os.environ.get("NAVER_CLIENT_SECRET")
    if not cid or not secret:
        return []
    url = f"{API_URL}?{urllib.parse.urlencode({'query': query, 'display': display, 'sort': 'date'})}"
    req = urllib.request.Request(url, headers={"X-NCP-APIGW-API-KEY-ID": cid, "X-NCP-APIGW-API-KEY": secret})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return parse_response(json.load(resp))
