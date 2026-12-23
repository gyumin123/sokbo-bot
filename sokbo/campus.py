"""대학별로 한 번씩: 같은 소식도 대학이 다르면 따로 보내고, 같은 대학의 같은 소식은 다시 보내지 않는다.

- different(): 두 제목이 서로 다른 대학의 소식인가 → 같은 사건으로 묶지 않는다
- keys(): 학생총회 소식의 (대학, 단계). 참석 인원이나 표현만 바뀐 기사는 같은 값이 된다.
  단계는 개의 → 가결·부결이고, 개의하지 못하면 무산이다. 분명하지 않으면 비워 두고 AI와 제목 비교에 맡긴다.
"""

import re

# 이름을 적어 둔다. '~대'를 모두 대학으로 보면 '조희대', '청와대', '시민연대'까지 걸린다. 없는 대학은 AI와 제목 비교에 맡긴다.
_NAMES = (
    "서울대 연세대 고려대 서강대 성균관대 한양대 중앙대 경희대 한국외대 서울시립대 건국대 동국대 홍익대 이화여대 숙명여대 성신여대 덕성여대 "
    "동덕여대 서울여대 국민대 숭실대 세종대 광운대 명지대 상명대 가톨릭대 한성대 서경대 삼육대 성공회대 총신대 한신대 서울과기대 서울교대 "
    "한국체대 한예종 방송통신대 카이스트 포스텍 유니스트 지스트 디지스트 인하대 인천대 아주대 경기대 가천대 단국대 용인대 수원대 한국항공대 "
    "한국공학대 경인교대 한경국립대 차의과학대 강원대 한림대 상지대 강릉원주대 가톨릭관동대 충북대 충남대 청주대 한국교원대 한국교통대 "
    "서원대 공주대 한밭대 한남대 배재대 목원대 대전대 우송대 순천향대 호서대 백석대 선문대 한서대 한국기술교육대 전북대 전주대 원광대 군산대 "
    "우석대 전남대 조선대 광주대 호남대 동신대 목포대 순천대 부산대 부경대 동아대 동의대 경성대 신라대 고신대 한국해양대 부산외대 부산교대 "
    "경북대 영남대 계명대 대구대 대구가톨릭대 안동대 금오공대 한동대 경일대 울산대 경상국립대 창원대 경남대 인제대 제주대").split()
_ALIAS = {"이대": "이화여대", "고대": "고려대", "건대": "건국대", "숙대": "숙명여대", "외대": "한국외대", "한국외국어대": "한국외대",
          "성대": "성균관대", "한대": "한양대", "시립대": "서울시립대", "서울과학기술대": "서울과기대", "이화여자대": "이화여대",
          "숙명여자대": "숙명여대", "성신여자대": "성신여대", "동덕여자대": "동덕여대", "덕성여자대": "덕성여대", "서울여자대": "서울여대",
          "포항공대": "포스텍", "한국예술종합학교": "한예종", "POSTECH": "포스텍", "KAIST": "카이스트", "UNIST": "유니스트",
          "GIST": "지스트", "DGIST": "디지스트"}
_UNIV = re.compile(
    r"(?<![가-힣A-Za-z])(" + "|".join(sorted([*_NAMES, *_ALIAS], key=len, reverse=True)) + r")(?:학교)?"
    r"(?=(?:에서|서|도|는|은|가|의|에|와|과|생|생들|총학[가-힣]*|학생[가-힣]*)?(?![가-힣A-Za-z]))")
_YONSEI = re.compile(r"(?<![가-힣])연대(?=\s?(?:전체\s?)?(?:학생총회|총학))")  # 그 밖의 '연대'는 대개 단체 이름이다
_CAMPUS = re.compile(r"총회|결의안|시국선언|총학|학생회|휴학|휴업|총장|등록금|정원|합격|입시|수시|정시|대자보|점거|농성|교수회|토론|정족수")

_ASSEMBLY = re.compile(r"총회|결의안|총학|정족수|(?:밤샘|철야)\s?토론")
_OTHER_BODY = re.compile(r"교수|교직원|직원|동문|이사회|대학원")  # 학생총회가 아닌 모임
_NOT_OPENED = re.compile(r"예정|예고|앞두|앞둔|여부|전망|추진|내일|모레|부족|모자라")
_QUORUM_MET = re.compile(r"충족|채워|채웠|넘겨|넘겼|넘어|성사|성립")
_INCIDENT = re.compile(r"부상|사망|숨져|숨진|체포|충돌|화재")  # 총회에서 난 사건은 총회 개의 소식이 아니다
_NOT_DECIDED = re.compile(r"(?:가결|부결|통과|채택|의결|무산)[가-힣]{0,2}\s?(?:여부|전망|예정|추진|앞두|촉구|요구)")
_PARTIAL = re.compile(r"\d\s?%\s?충족|\d명\s?중\s?\d|정회|이탈|산회")  # 아직 모이는 중이거나 멈춘 상태
_AGENDA = re.compile(r"안건\s?([2-9])|([2-9])\s?호\s?안건")  # 두 번째 안건부터는 따로 센다
_OTHER_VOTE = re.compile(r"탄핵(?:소추)?안?\s?(?:가결|부결|통과|의결)|소집\s?(?:의결|가결)")  # 규탄 대상인 국회 표결, 총회를 열기로 한 의결
_STAGES = (
    ("무산", re.compile(r"무산|불성립|미달")),
    ("부결", re.compile(r"부결")),
    ("가결", re.compile(r"가결|통과|채택|의결(?!\s?정족수)|결의(?![가-힣])"
                      r"|결(?:의안?)?\s?가?\.\.\.")),
    ("표결", re.compile(r"표결|투표")),  # 아직 결과가 아니므로 keys()에서는 비운다
    ("", _PARTIAL),
    ("개의", re.compile(r"개의|개회|개최|열려|열렸|성사|성립|정족수|참석|참여|모여|모였|운집|만에|년\s?만")),
)


def universities(title: str) -> set[str]:
    names = {_ALIAS.get(n, n) for n in _UNIV.findall(title)}
    if _YONSEI.search(title):
        names.add("연세대")
    if "서연고" in title:
        names |= {"서울대", "연세대", "고려대"}
    return names


def different(a: str, b: str) -> bool:
    if not (_CAMPUS.search(a) and _CAMPUS.search(b)):
        return False
    ua, ub = universities(a), universities(b)
    return bool(ua and ub) and not ua & ub


def keys(title: str) -> set[tuple[str, str]]:
    """학생총회 소식이면 {(대학, 단계)}, 아니거나 분명하지 않으면 빈 집합."""
    title = _OTHER_VOTE.sub(" ", title)
    if not _ASSEMBLY.search(title) or _OTHER_BODY.search(title) or _INCIDENT.search(title):
        return set()
    stage = next((name for name, words in _STAGES if words.search(title)), "")
    if stage in ("", "표결"):
        return set()
    if stage == "개의":
        unsure = _NOT_OPENED.search(title) and not _QUORUM_MET.search(title)
    else:
        unsure = _NOT_DECIDED.search(title)
        agenda = _AGENDA.search(title)
        stage += (agenda[1] or agenda[2]) if agenda else ""
    return set() if unsure else {(u, stage) for u in universities(title)}


def unsent(title: str, sent: list[str]) -> set[tuple[str, str]]:
    """keys(title) 중 아직 보내지 않은 것. 표결 결과를 이미 보냈으면 그 대학의 개의도 보낸 것으로 친다."""
    done = set().union(*(keys(s) for s in sent))
    done |= {(u, "개의") for u, stage in done if stage.startswith(("가결", "부결"))}
    return keys(title) - done
