import sqlite3
import unittest

from sokbo import guard
from sokbo.events import EventStore
from sokbo.pipeline import Pipeline
from tests.test_pipeline import NOW, FakeLLM, art


class GuardRules(unittest.TestCase):
    def check(self, a, b, reason):
        self.assertEqual(guard.different(a, b), reason, (a, b))
        self.assertEqual(guard.different(b, a), reason, (b, a))

    def test_region(self):
        self.check("대전 숙박시설 화재…1명 심정지", "부산 숙박시설 화재…1명 심정지", "지역이 다름")
        self.check("경기 수원 공장 화재", "경기 파주 공장 화재", "지역이 다름")
        self.check("일본 홋카이도 규모 6.1 지진", "대만 화롄 규모 6.1 지진", "지역이 다름")

    def test_region_not_sure(self):
        self.check("대전 숙박시설 화재", "숙박시설 화재로 1명 사망", "")                     # 한쪽에 지역이 없음
        self.check("경북 의성 산불", "경북 산불 사흘째", "")                                 # 넓은 이름과 좁은 이름
        self.check("의정부~창동 열차 운행중단…사다리차 전도", "사다리차 전도…서울지하철 1호선 차질", "")  # 노선 사고
        self.check("서울서 정상회담", "부산서 정상회담", "")                                 # 사건·사고가 아님
        self.check("대전 모텔 화재 부상자 숨져", "서울아산병원 이송 화재 부상자 숨져", "")

    def test_person(self):
        self.check("김철수 의원 구속", "박영희 의원 구속", "인물이 다름")
        self.check("김철수 의원 구속", "국힘 김철수 구속…법원 \"증거인멸 우려\"", "")
        self.check("'퇴직금 미지급' 쿠팡CFS 전현직 대표 1심서 무죄", "엄성환 전 대표 1심서 무죄", "")
        self.check("김철수 의원 구속", "박영희 의원 \"유감\"", "")

    def test_round(self):
        self.check("로또 1255회 당첨번호", "로또 1256회 당첨번호", "회차가 다름")
        self.check("1255회 로또 1등 14명", "로또 1255회 당첨번호", "")
        self.check("제3회 추경안 의결", "제4회 추경안 의결", "회차가 다름")
        self.check("北, 올해 10회 발사", "北, 올해 11회 발사", "")

    def test_market(self):
        self.check("코스피 1% 하락", "뉴욕증시 1% 하락", "증시가 다름")
        self.check("뉴욕증시 급락에 코스피 하락", "코스피 하락", "")
        self.assertEqual(guard.markets("다우존스 보도"), set())
        self.assertTrue(guard.unsent_close("뉴욕증시 하락 마감…다우 1.62%↓", ["뉴욕증시 하락…다우 1.2%↓"]))
        self.assertFalse(guard.unsent_close("코스피 5010 마감", ["코스피, 2.36% 내린 5010.04 마감"]))

    def test_new_fact(self):
        self.assertEqual(guard.new_fact("대전 화재 사망자 3명으로 늘어", ["대전 화재 1명 사망"]), "사망자 1명→3명")
        self.assertEqual(guard.new_fact("대전 화재 1명 사망", ["대전 화재 1명 숨져"]), "")
        self.assertEqual(guard.new_fact("1호선 열차 운행 재개", ["1호선 사다리차 전도"]), "복구·해제")
        self.assertEqual(guard.new_fact("1호선 정상 운행", ["1호선 열차 운행 재개"]), "")
        self.assertEqual(guard.new_fact("1호선 오후 9시 운행 재개 예정", ["1호선 사다리차 전도"]), "")


class GuardInPipeline(unittest.TestCase):
    """LLM이 늘 '첫 번째 속보와 같다'고 답해도 규칙이 바로잡는지."""

    def setUp(self):
        self.p = Pipeline(EventStore(sqlite3.connect(":memory:"), llm=FakeLLM(True)))

    def send(self, title, source="연합뉴스"):
        return [m.label for m in self.p.process([art(title, source)], NOW)]

    def test_other_region_sent(self):
        self.assertEqual(self.send("[속보] 대전 숙박시설 화재…1명 심정지"), ["[속보]"])
        self.assertEqual(self.send("[속보] 부산 숙박시설 화재…1명 심정지"), ["[속보]"])
        self.assertEqual(self.send("[속보] 대전 모텔 불…1명 심정지", "뉴시스"), [])

    def test_death_toll_sent_once(self):
        self.send("[속보] 대전 숙박시설 화재…1명 심정지")
        self.assertEqual(self.send("[속보] 대전 숙박시설 화재 3명 사망"), ["[후속]"])
        self.assertEqual(self.send("[속보] 대전 숙박시설 화재 사망 3명", "뉴시스"), [])

    def test_first_urgent_sent(self):
        self.send("[속보] 北 탄도미사일 발사")
        self.assertEqual(self.send("[긴급] 합참 \"미사일 동해로 발사\""), ["[긴급]"])
        self.assertEqual(self.send("[긴급] 일본 \"北 미사일 낙하\"", "뉴시스"), [])

    def test_correction_with_number_only(self):
        self.send("[속보] 대전 숙박시설 화재로 3명 사망 5명 부상 확인")
        self.assertEqual(self.send("[정정] 대전 숙박시설 화재로 2명 사망 5명 부상 확인"), ["[정정]"])


if __name__ == "__main__":
    unittest.main()
