"""가드레일: 제목만 보고 확실히 알 수 있는 것은 AI에게 묻지 않고 규칙으로 정한다.

- different(): 두 제목이 분명히 다른 사건인가 (지역·인물·회차·증시·대학이 다름) → 같은 사건으로 묶지 않는다
- new_fact(): 이미 보낸 사건이라도 꼭 알려야 할 변화인가 (사망자 증가, 복구·해제) → AI가 중복이라 해도 보낸다
- unsent_close(): 아직 마감을 보내지 않은 증시의 마감 소식인가 → 새 속보로 보낸다

애매하면 아무 판단도 하지 않고("") AI와 제목 비교에 맡긴다. 여기서 잘못 정하면 되돌릴 곳이 없기 때문이다.
날짜와 지진 규모는 일부러 넣지 않았다. 같은 소식도 언론사마다 다르게 쓴다 (예: 현지 18일/한국 19일, 규모 5.6/5.8).
"""

import re

from . import campus

# --- 증시 ---------------------------------------------------------------
_MARKETS = {
    "코스피": ("코스피",), "코스닥": ("코스닥",),
    "뉴욕증시": ("뉴욕증시", "미 증시", "나스닥", "다우지수", "다우 ", "S&P500"),
    "일본증시": ("닛케이", "도쿄증시", "일본증시"),
    "중국증시": ("상하이종합", "상하이지수", "항셍", "중국증시", "홍콩증시"),
}
_CLOSE = re.compile(r"마감|마쳤|마쳐|마친")


def markets(title: str) -> set[str]:
    return {m for m, words in _MARKETS.items() if any(w in title for w in words)}


def closed_markets(title: str) -> set[str]:
    """마감 수치를 전한 증시. '코스닥, 0.47% 오른 746.92에 마감' → {'코스닥'}."""
    return markets(title) if _CLOSE.search(title) and re.search(r"\d", title) else set()


def unsent_close(core: str, sent: list[str]) -> bool:
    return bool(closed_markets(core) - set().union(*(closed_markets(s) for s in sent)))


# --- 지역 (사건·사고 제목에서만) ------------------------------------------
_INCIDENT = re.compile(r"화재|불길|산불|[서에] 불|불[…·,\"' ]|불$|폭발|붕괴|추락|전복|침몰|지진|사고|흉기|살해|살인|강도|"
                       r"총격|사망|숨져|숨진|심정지|실종|고립|돌진|전도|탈선")
# 다른 뜻으로도 흔히 쓰는 이름(구리·이천·예산·고령·강진·양산·화성·영광 등)과 여러 도시에 있는 구 이름은 뺐다
_REGIONS = {
    "서울": "강남구 서초구 송파구 강동구 마포구 용산구 영등포구 구로구 금천구 관악구 동작구 양천구 은평구 서대문구 종로구 "
          "성북구 강북구 도봉구 노원구 중랑구 동대문구 성동구 광진구",
    "부산": "해운대 사상구 사하구 금정구 부산진구 수영구", "대구": "수성구 달서구 달성군", "인천": "부평 계양구 연수구 미추홀구 강화군 남동구",
    "대전": "유성구 대덕구", "울산": "울주군", "세종시": "", "광주": "광산구",
    "경기": "수원 성남 용인 고양시 안양 안산 부천 평택 의정부 파주 김포 남양주 하남 오산 군포 의왕 여주 양평 가평 연천 포천 동두천",
    "강원": "춘천 원주 강릉 속초 삼척 태백 홍천 횡성 평창 철원 양양", "충북": "청주 충주 제천 음성군 진천 옥천 괴산 단양",
    "충남": "천안 아산 서산 당진 논산 보령 태안 서천 금산 청양", "전북": "전주 군산 익산 정읍 남원 김제 고창 임실 순창 새만금",
    "전남": "목포 여수 순천 나주 광양 해남 완도 신안 담양 곡성 구례 고흥 화순 함평", "경북": "포항 경주 안동 구미시 영천 문경 경산 "
    "의성 청송 영덕 울진 봉화 울릉", "경남": "창원 김해 거제 통영 밀양 함안 창녕 남해군 하동 산청 함양 거창 합천", "제주": "서귀포",
    "일본": "도쿄 오사카 홋카이도 후쿠오카 규슈", "중국": "베이징 상하이 간쑤성 쓰촨 신장 홍콩", "대만": "타이베이 화롄", "미국": "뉴욕 캘리포니아 텍사스 "
    "플로리다 알래스카", "튀르키예": "이스탄불", "인도네시아": "자카르타 수마트라", "필리핀": "마닐라 민다나오", "베트남": "하노이 호찌민",
    "태국": "방콕 파타야", "러시아": "모스크바 캄차카", "우크라이나": "키이우", "프랑스": "", "영국": "런던",
}
_WIDE = [w.strip() for w in _REGIONS]
# 노선 사고는 한 사건이 여러 시·도에 걸친다 (예: 의정부~창동 1호선)
_LINE = re.compile(r"호선|지하철|전철|열차|철도|KTX|고속도로|여객기|항공기")
_LOCAL = {l: w for w, ls in _REGIONS.items() for l in ls.split()}


def _regions(title: str) -> tuple[set[str], set[str]]:
    """(시·도나 나라, 그 안의 시·군·구)"""
    def has(name: str) -> bool:  # '울산' 속 '산'처럼 낱말 중간은 빼고, 아산병원·인천대 같은 기관 이름도 뺀다
        return re.search(rf"(?<![가-힣]){name}(?![가-힣]*병원|대\b|대학|물)", title) is not None
    local = {l for l in _LOCAL if has(l)}
    return {w for w in _WIDE if has(w)} | {_LOCAL[l] for l in local}, local


def _different_region(a: str, b: str) -> bool:
    if not (_INCIDENT.search(a) and _INCIDENT.search(b)) or _LINE.search(a) or _LINE.search(b):
        return False
    (wa, la), (wb, lb) = _regions(a), _regions(b)
    if not wa or not wb:
        return False
    return not wa & wb or (bool(la) and bool(lb) and not la & lb)


# --- 인물 (인사·수사·재판 제목에서만) ---------------------------------------
_PERSONAL = re.compile(r"구속|체포|기소|영장|소환|송치|선고|징역|무죄|유죄|압수수색|임명|지명|내정|사의|사퇴|사임|해임|파면|면직|별세|취임|선임")
_NAME = re.compile(
    r"(?<![가-힣])([김이박최정강조윤장임한오서신권황안송류전홍고문양손배백허유남심노하곽성차주우구민진지엄채원천방공현함변염추도소석선설마길연위표명기반라왕금옥육인맹제모탁국여어은편용]"
    r"[가-힣]{2})\s?(?:(?:전|前|신임|현)\s?)?"
    r"(?:의원|장관|차관|총리|대표|회장|부회장|사장|총재|총장|검사|판사|대법관|재판관|시장|지사|군수|구청장|교육감|감독|위원장|수석|실장|비서관|후보|교수|씨)")


def _people(title: str) -> set[str]:
    # '전현직 대표', '문체부 장관', '전북대 교수'처럼 이름이 아닌 것은 뺀다 (이런 글자로 끝나는 이름은 판단하지 않는다)
    return {n for n in _NAME.findall(title) if n[-1] not in "직부시대특등도청처군구당"}


def _different_person(a: str, b: str) -> bool:
    act = set(_PERSONAL.findall(a)) & set(_PERSONAL.findall(b))
    pa, pb = _people(a), _people(b)
    # 한쪽 이름이 다른 제목 어디에라도 있으면 같은 사람 이야기일 수 있다
    return bool(act and pa and pb) and not any(p in b for p in pa) and not any(p in a for p in pb)


# --- 회차 ----------------------------------------------------------------
_ROUND = re.compile(r"제\s?(\d+)\s?회(?:차|\b)|(\d{2,})\s?회차|(\d{3,})\s?회\s?(?:로또|연금복권)|(?:로또|연금복권)\D{0,6}(\d{3,})\s?회")


def different(a: str, b: str) -> str:
    """두 제목이 분명히 다른 사건이면 이유, 아니면 빈 문자열."""
    ra, rb = ({"".join(m) for m in _ROUND.findall(t)} for t in (a, b))
    if ra and rb and not ra & rb:
        return "회차가 다름"
    ma, mb = markets(a), markets(b)
    if ma and mb and not ma & mb:
        return "증시가 다름"
    if _different_region(a, b):
        return "지역이 다름"
    if campus.different(a, b):
        return "대학이 다름"
    if _different_person(a, b):
        return "인물이 다름"
    return ""


# --- 꼭 알릴 변화 ----------------------------------------------------------
_DEATHS = re.compile(r"(?:사망자?|사망자 수|숨진 사람)\s?(\d+)명|(\d+)명\s?(?:이|은|모두|전원|이 모두)?\s?(?:사망|숨져|숨진|숨졌|목숨)")
_DEATH_WORD = re.compile(r"사망|숨져|숨진|숨졌|목숨")
_RESOLVED = re.compile(r"복구 완료|복구돼|운행 ?재개|정상 ?운행|완진|진화 완료|큰불 잡|(?:특보|경보|주의보|통제|대피령|대피)\S* 해제")


def deaths(title: str) -> int:
    """제목에 나온 사망자 수. 수 없이 '숨져'라고만 하면 1명, 없으면 0명."""
    found = [int(a or b) for a, b in _DEATHS.findall(title)]
    return max(found) if found else int(bool(_DEATH_WORD.search(title)))


def new_fact(core: str, sent: list[str]) -> str:
    """이미 보낸 사건의 꼭 알려야 할 변화면 이유, 아니면 빈 문자열."""
    if _INCIDENT.search(core) and any(_INCIDENT.search(s) for s in sent):
        before, after = max(map(deaths, sent)), deaths(core)
        if _DEATHS.search(core) and after > before:
            return f"사망자 {before}명→{after}명"
    if _RESOLVED.search(core) and not re.search(r"예정|예상|전망|미정", core) and not any(_RESOLVED.search(s) for s in sent):
        return "복구·해제"
    return ""
