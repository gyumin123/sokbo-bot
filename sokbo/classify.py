"""말머리(태그) 인식과 분류. 프로젝트 지침 3장을 그대로 옮긴 것이다.

- [ ], 【 】, < >, ( ) 로 감싼 것을 모두 말머리로 본다.
- 제목 어디에 있어도 인정하고, 괄호 안 띄어쓰기는 무시한다.
- [속보/종합]·[단독·속보]처럼 한 괄호에 이어 쓴 말머리는 각각 말머리로 본다.
- 말머리가 여러 개면 우선순위가 높은 분류를 따른다: 정정 > 발송 > 조건부 > 제외 > 후속전용.
  (예: [1보 정정] → 정정, [단독][속보] → 발송, [특징주]...(종합) → 조건부)
- (종합)·[종합2보]·[상보]는 "후속전용"이다. 실제 RSS에서 일반 기사 끝에도 (종합)이 매우 많이 붙기 때문에,
  이미 보낸 속보와 같은 사건일 때만 [후속]으로 보내고 단독으로는 보내지 않는다.
"""

import re
from dataclasses import dataclass

SEND, CONDITIONAL, CORRECTION, EXCLUDE, FOLLOWUP, NONE = "send", "conditional", "correction", "exclude", "followup", "none"

_BRACKETS = re.compile(r"\[([^\[\]]{1,15})\]|【([^【】]{1,15})】|<([^<>]{1,15})>|\(([^()]{1,15})\)")

SEND_TAGS = {"속보", "긴급", "긴급속보"}
SEND_PATTERNS = [re.compile(p) for p in (r"^\d+보$", r"^\d+신$")]
FOLLOWUP_ONLY_TAGS = {"상보"}
FOLLOWUP_ONLY_PATTERNS = [re.compile(r"^종합\d*보?$")]
CONDITIONAL_TAGS = {"단독", "특종", "전문", "특징주", "공시", "마감시황"}
CORRECTION_TAGS = {"정정", "바로잡습니다"}
CORRECTION_PATTERNS = [re.compile(r"^\d+보정정$")]
EXCLUDE_TAGS = {
    # 형식
    "포토", "사진", "포토뉴스", "화보", "영상", "동영상", "VOD", "쇼츠", "그래픽", "카드뉴스", "인포그래픽",
    # 의견
    "사설", "칼럼", "기고", "시론", "논단", "데스크칼럼", "기자수첩",
    # 기획
    "기획", "연재", "시리즈", "르포", "현장", "탐사", "심층", "인터뷰", "일문일답",
    # 해설
    "분석", "해설", "진단", "전망", "이슈", "팩트체크",
    # 생활·알림
    "날씨", "부고", "인사", "동정", "게시판", "알림", "사고",
    # 홍보
    "보도자료", "PR", "AD", "기업뉴스", "신제품",
}
FOLLOWUP_PATTERNS = [re.compile(p) for p in (r"^[2-9]\d*보$", r"^종합\d*보?$", r"^상보$", r"^[2-9]\d*신$")]

_JOINERS = re.compile(r"[\s/·ㆍ・•,+|]+")  # 한 괄호 안 말머리 사이 구분자

_RANK = {CORRECTION: 5, SEND: 4, CONDITIONAL: 3, EXCLUDE: 2, FOLLOWUP: 1, NONE: 0}


@dataclass
class Classified:
    category: str
    tags: list[str]          # 인식된 말머리(띄어쓰기 제거, 대소문자 그대로)
    label_tags: list[str]    # 분류에 쓰인 말머리
    core: str                # 말머리를 뺀 본문 제목
    is_followup: bool        # 2보·종합·상보처럼 후속 보도 표시가 있는지


def _tag_category(tag: str) -> str:
    t = tag.upper() if tag.isascii() else tag
    if t in CORRECTION_TAGS or any(p.match(t) for p in CORRECTION_PATTERNS):
        return CORRECTION
    if t in SEND_TAGS or any(p.match(t) for p in SEND_PATTERNS):
        return SEND
    if t in FOLLOWUP_ONLY_TAGS or any(p.match(t) for p in FOLLOWUP_ONLY_PATTERNS):
        return FOLLOWUP
    if t in CONDITIONAL_TAGS:
        return CONDITIONAL
    if t in EXCLUDE_TAGS:
        return EXCLUDE
    return NONE


def extract_tags(title: str) -> tuple[list[str], str]:
    """제목에서 말머리를 뽑고, 말머리로 인정된 괄호만 지운 제목을 돌려준다."""
    tags: list[str] = []

    def repl(m: re.Match) -> str:
        raw = next(g for g in m.groups() if g is not None)
        tag = re.sub(r"\s+", "", raw)
        if _tag_category(tag) != NONE:
            tags.append(tag)
            return " "
        # [속보/종합], [단독·속보], [속보·1보]처럼 한 괄호에 여러 말머리를 이어 쓴 경우:
        # 나눈 조각이 모두 말머리일 때만 인정한다 ((美·中) 같은 본문 괄호는 그대로 둔다)
        parts = [p for p in _JOINERS.split(raw) if p]
        if len(parts) > 1 and all(_tag_category(p) != NONE for p in parts):
            tags.extend(parts)
            return " "
        return m.group(0)  # 말머리가 아닌 괄호(예: (서울=연합뉴스))는 그대로 둔다

    stripped = _BRACKETS.sub(repl, title)
    core = re.sub(r"\s+", " ", stripped).strip(" -·:|")
    return tags, core


def classify(title: str) -> Classified:
    tags, core = extract_tags(title)
    best, used = NONE, []
    for tag in tags:
        cat = _tag_category(tag)
        if _RANK[cat] > _RANK[best]:
            best, used = cat, [tag]
        elif cat == best and cat != NONE:
            used.append(tag)
    followup = any(p.match(t) for t in tags for p in FOLLOWUP_PATTERNS)
    return Classified(category=best, tags=tags, label_tags=used, core=core, is_followup=followup)
