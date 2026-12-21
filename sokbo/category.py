"""속보 분야 분류와 받을 분야 설정.

- 분야는 LLM이 제목을 보고 정한다. LLM이 없거나 실패·한도 초과면 키워드 규칙으로 정하고,
  그래도 모르면 "기타"로 둔다. "기타"와 [긴급]은 받을 분야 설정과 상관없이 항상 보낸다
  (분류를 잘못해서 중요한 속보를 놓치지 않도록).
- 받을 분야 기본값은 .env의 SOKBO_CATEGORIES (쉼표 구분, 비우면 전체).
- 카카오톡 방·텔레그램 채팅마다 "@봇 분야 정치 경제"로 따로 정할 수 있고, room_prefs.json에 저장한다.
"""

import json
import logging
import os
import re
import threading
from pathlib import Path

log = logging.getLogger("sokbo.category")

CATEGORIES = ["정치", "경제", "사회", "국제", "북한", "재난·사고", "IT·과학", "문화·연예", "스포츠"]
OTHER = "기타"

# 사람이 쓰는 여러 표현 → 분야 이름
ALIASES = {
    "정치": "정치", "경제": "경제", "증시": "경제", "금융": "경제", "사회": "사회", "국제": "국제", "세계": "국제",
    "해외": "국제", "북한": "북한", "재난": "재난·사고", "사고": "재난·사고", "재난사고": "재난·사고",
    "it": "IT·과학", "과학": "IT·과학", "it과학": "IT·과학", "문화": "문화·연예", "연예": "문화·연예",
    "문화연예": "문화·연예", "스포츠": "스포츠", "체육": "스포츠",
}

# LLM이 없을 때 쓰는 단순 키워드 규칙. 위에서부터 먼저 걸리는 분야로 정한다.
KEYWORDS = [
    ("북한", ["북한", "북측", "김정은", "조선중앙", "평양", "탄도미사일", "북 미사일", "합참"]),
    ("재난·사고", ["지진", "화재", "폭발", "붕괴", "추락", "침몰", "사망자", "실종", "산불", "태풍", "호우",
                 "대피", "정전", "참사", "사고", "폭설", "한파", "쓰나미"]),
    ("국제", ["美", "中", "日", "트럼프", "바이든", "백악관", "중국", "일본", "러시아", "우크라", "이스라엘",
             "유엔", "UN", "나토", "EU", "외신", "푸틴", "시진핑", "가자"]),
    ("정치", ["대통령", "국회", "여당", "야당", "민주당", "국민의힘", "총리", "장관", "탄핵", "대선", "총선",
             "의원", "정부", "청와대", "대통령실", "국무회의", "개헌", "선관위"]),
    ("경제", ["코스피", "코스닥", "환율", "금리", "한은", "증시", "주가", "원/달러", "물가", "수출", "GDP",
             "기재부", "부동산", "공정위", "삼성전자", "현대차", "실적", "유가"]),
    ("IT·과학", ["AI", "인공지능", "반도체", "누리호", "발사체", "위성", "과기정통부", "해킹", "카카오", "네이버",
               "구글", "애플", "오픈AI"]),
    ("스포츠", ["올림픽", "월드컵", "국가대표", "감독", "선수", "KBO", "축구", "야구", "골프", "손흥민"]),
    ("문화·연예", ["배우", "가수", "아이돌", "드라마", "영화", "BTS", "콘서트", "별세", "노벨문학"]),
    ("사회", ["경찰", "검찰", "법원", "구속", "체포", "기소", "수사", "재판", "판결", "영장", "교육부", "의대",
             "파업", "시위", "선고", "지법", "고법", "대법원"]),
]

PROMPT = (
    "뉴스 속보 제목의 분야를 다음 중 하나로 정하라: " + ", ".join(CATEGORIES) + ", " + OTHER + ". "
    "사건·사고·재해·대형 사고는 재난·사고, 북한 관련은 북한, 외국 정부·국제 정세는 국제, "
    "법원·검찰·경찰·교육·노동은 사회로 본다. "
    '반드시 JSON 한 줄로만 답하라: {"category": "분야"}'
)


def keyword_guess(title: str) -> str:
    for cat, words in KEYWORDS:
        if any(w in title for w in words):
            return cat
    return OTHER


def normalize(name: str) -> str | None:
    """사용자가 쓴 분야 이름 → 정식 이름. 모르는 이름이면 None."""
    key = re.sub(r"[\s·/.,]", "", name).lower()
    if name in CATEGORIES or name == OTHER:
        return name
    return ALIASES.get(key)


def parse_list(text: str) -> list[str]:
    """'정치, 경제 IT' → ['정치', '경제', 'IT·과학']. 모르는 단어는 버린다."""
    out = []
    for w in re.split(r"[\s,]+", text.strip()):
        c = normalize(w) if w else None
        if c and c != OTHER and c not in out:
            out.append(c)
    return out


def apply_choice(current: list[str], arg: str) -> list[str] | None:
    """방에서 고른 분야 반영. '전체' → [] , '정치' 하나 → 켜기/끄기, '정치 경제' → 그대로 설정.
    아는 분야가 하나도 없으면 None. 아홉 분야를 모두 켜면 전체([])로 본다."""
    if "전체" in arg:
        return []
    picked = parse_list(arg)
    if not picked:
        return None
    if len(picked) == 1:
        c = picked[0]
        cats = [x for x in current if x != c] if c in current else current + [c]
    else:
        cats = picked
    return [] if set(cats) == set(CATEGORIES) else cats


class Categorizer:
    def __init__(self, llm=None):
        self.llm = llm

    def __call__(self, title: str) -> str:
        if self.llm is not None:
            out = self.llm.chat(PROMPT, f"제목: {title}", max_tokens=30)
            if out:
                try:
                    cat = normalize(str(json.loads(out[out.index("{"):out.rindex("}") + 1])["category"]))
                    if cat:
                        return cat
                except (ValueError, KeyError, json.JSONDecodeError):
                    pass
                log.warning("LLM 분야 응답 해석 실패: %r", out[:80])
        return keyword_guess(title)


def default_categories() -> list[str]:
    """.env SOKBO_CATEGORIES (비우면 전체)."""
    return parse_list(os.environ.get("SOKBO_CATEGORIES", ""))


def wanted(msg, categories: list[str]) -> bool:
    """이 메시지를 보낼지. 빈 목록=전체, [긴급]과 분류 못 한 속보는 항상 보낸다."""
    if not categories or msg.label == "[긴급]":
        return True
    cat = getattr(msg, "category", "") or OTHER
    return cat == OTHER or cat in categories


class RoomPrefs:
    """카카오톡 방별 받을 분야 (room_prefs.json). 게이트웨이 스레드와 발송 스레드가 함께 쓰므로 잠금을 건다."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        try:
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}

    def get(self, room: str) -> list[str] | None:
        """방에 저장된 설정. 저장한 적 없으면 None (기본값을 따름)."""
        with self._lock:
            v = self._data.get(room)
            return list(v) if v is not None else None

    def set(self, room: str, categories: list[str] | None) -> None:
        with self._lock:
            if categories is None:
                self._data.pop(room, None)
            else:
                self._data[room] = categories
            self._write()

    def move(self, old: str, new: str) -> None:
        """방 키가 바뀌었을 때 분야·제외·관심·방해 금지·요약 설정을 새 키로 옮긴다 (새 키에 이미 있는 설정은 둔다)."""
        with self._lock:
            for key in [k for k in self._data if k == old or k.endswith(":" + old)]:
                self._data.setdefault(key[:-len(old)] + new, self._data[key])
                del self._data[key]
            self._write()

    def _write(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)
