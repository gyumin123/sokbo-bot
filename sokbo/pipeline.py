"""새로 수집된 기사 → 발송할 메시지. 프로젝트 지침 3~5장 규칙을 적용한다.

판단 순서
1. 말머리 분류: 제외·말머리 없음 → 버림. 조건부 → 설정에서 허용한 말머리만 통과.
2. 발행 시각이 max_age_hours(기본 3시간)보다 오래되면 버림. 시각이 없으면 수집 시각으로 본다.
3. 환율·주식 시황(market_morning_hours를 정했을 때): 항목마다 오전의 첫 기사만 보내고 그날은 더 보내지 않음 (market.py)
4. 같은 사건 찾기
   - 처음 보는 사건: [속보] 새 메시지 (같은 주기에 들어온 다른 언론사는 "외 N곳"으로 합침)
   - 이미 보낸 사건 + 정정 말머리: [정정] 메시지
   - 이미 보낸 사건 + 후속 말머리(2보·종합·상보 등) + 새 내용: [후속] 메시지
     (새 내용인지는 그 사건으로 보낸 제목 전체와 비교하고, LLM이 있으면 LLM이 판단한다)
   - 처음 보는 사건인데 (종합)·상보·정정만 붙은 기사: 보내지 않음
   - 그 밖에는 출처 수만 늘리고 보내지 않음
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import campus, guard
from .classify import CONDITIONAL, CORRECTION, EXCLUDE, FOLLOWUP, SEND, classify
from .events import EventStore, containment, similarity
from .market import MarketDaily, items as market_items
from .models import Article

log = logging.getLogger("sokbo.pipeline")

DEFAULT_RULES = {
    "max_age_hours": 3,
    # 조건부 말머리 중 발송할 것. 증시 속보 채널이면 "특징주", "공시", "마감시황"을 추가한다.
    "conditional_send": ["전문"],  # 단독·특종은 중요도를 자동 판단할 수 없어 기본은 끔
    "same_event_threshold": 0.3,   # 같은 사건으로 볼 제목 유사도 (실제 기사로 조정: 0.3)
    "new_content_threshold": 0.8,  # 이미 보낸 내용과 이 이상 비슷하면 새 내용이 없다고 본다
    "covered_threshold": 0.9,      # 새 숫자가 없고 글자의 이 비율 이상이 이미 보낸 제목들에 있으면 새 내용이 없다고 본다
    "event_window_hours": 6,
    # [시작 시, 끝 시]: 환율·주식 시황은 이 사이(한국 시간)에 항목마다 하루 한 번만. None이면 제한 없음
    "market_morning_hours": None,
}


@dataclass
class Message:
    kind: str            # breaking / followup / correction
    label: str           # [속보] [긴급] [단독] [후속] [정정] ...
    core: str
    source: str
    others: int
    published: datetime
    link: str
    previous: str = ""   # 정정일 때 기존 내용
    event_id: int = 0
    category: str = ""   # 분야 (받을 분야 거르기에 씀, 본문 형식에는 넣지 않음)

    def render(self) -> str:
        src = self.source + (f" 외 {self.others}곳" if self.others else "")
        lines = [f"{self.label} {self.core}"]
        if self.kind == "correction" and self.previous:
            lines.append(f"- 바뀐 내용: (기존) {self.previous} → (정정) {self.core}")
        lines += [f"- 출처: {src}", f"- 시각: {self.published.strftime('%Y-%m-%d %H:%M')}", f"- 링크: {self.link}"]
        return "\n".join(lines)


def _label(tags: list[str], category: str) -> str:
    if any(t.startswith("긴급") for t in tags):
        return "[긴급]"
    if category == CONDITIONAL:
        return f"[{tags[0]}]"
    return "[속보]"


class Pipeline:
    def __init__(self, events: EventStore, rules: dict | None = None, categorize=None, journal=None):
        self.rules = {**DEFAULT_RULES, **(rules or {})}
        self.journal = journal        # 선택: sokbo.journal.Journal (판단 기록, /why 에 씀)
        self.last_new_info_by_ai = False
        self._urgent_sent: set[int] = set()  # [긴급]을 이미 보낸 사건
        self.categorize = categorize  # 선택: 제목 → 분야 (sokbo.category.Categorizer)
        self.events = events
        self.events.threshold = self.rules["same_event_threshold"]
        self.events.window = timedelta(hours=self.rules["event_window_hours"])
        hours = self.rules["market_morning_hours"]
        self.market = MarketDaily(events.db, hours) if hours else None

    def accept(self, a: Article, now: datetime):
        c, published, reason, _ = self.check(a, now)
        return None if reason else (c, published)

    def check(self, a: Article, now: datetime):
        """(분류, 발행 시각, 거른 이유 코드 또는 "", 설명)."""
        c = classify(a.title)
        published = a.published or a.collected_at
        if c.category == CONDITIONAL and not set(c.label_tags) & set(self.rules["conditional_send"]):
            return c, published, "conditional", "/".join(c.label_tags)
        if c.category == EXCLUDE:
            return c, published, "excluded", "/".join(c.tags)
        if c.category not in (SEND, CONDITIONAL, CORRECTION, FOLLOWUP) or not c.core:
            return c, published, "label", ""
        age = now - published
        if age > timedelta(hours=self.rules["max_age_hours"]):
            return c, published, "old", f"{age.total_seconds() / 3600:.0f}시간 전 기사"
        return c, published, "", ""

    def _note(self, a: Article, published, verdict: str, reason: str, detail: str = "", core: str = "",
              event_id: int = 0, now: datetime | None = None) -> None:
        if self.journal is not None:
            self.journal.record(title=a.title, core=core, source=a.source, link=a.link, published=published,
                                verdict=verdict, reason=reason, detail=detail, event_id=event_id, now=now)

    def _related(self, ev, core: str, now: datetime) -> list[str]:
        """이 사건과, 글자가 꽤 겹치는 다른 사건의 보낸 제목. 같은 변화를 사건마다 되풀이해 보내지 않으려는 것."""
        return ev.sent_cores + [s for e in self.events.recent(now) if e.id != ev.id
                                for s in e.sent_cores if containment(core, s) >= 0.4]

    def has_new_info(self, ev, core: str) -> bool:
        """후속 기사에 아직 보내지 않은 사실이 있는지. LLM이 답하지 못하면 글자·숫자 비교로 정한다."""
        self.last_new_info_by_ai = False
        fact = guard.new_fact(core, ev.sent_cores)
        if fact:
            log.info("가드레일: 꼭 알릴 변화라 보냄 (%s): %s", fact, core)
            return True
        if campus.keys(core):  # 학생총회 소식: 참석 인원만 바뀐 것은 새 사실이 아니다
            return bool(campus.unsent(core, ev.sent_cores))
        new_number = ev.has_new_number(core)
        if not new_number and ev.best_match(core) >= self.rules["new_content_threshold"]:
            return False
        answer = self.events.llm.has_new_info(core, ev.sent_cores) if self.events.llm else None
        if answer is not None:
            self.last_new_info_by_ai = True
            log.info("AI 판단: 후속 %s: %s", "보냄" if answer else "새 사실 없어 안 보냄", core)
            return answer
        return new_number or ev.coverage(core) < self.rules["covered_threshold"]

    def _start_event(self, a: Article, c, published, now: datetime, pending: dict[int, Message]) -> Message:
        """처음 보내는 사건: 기록하고 [속보] 메시지를 만든다."""
        cat = self.categorize(c.core) if self.categorize else ""
        ev = self.events.create(c.core, a.source, a.link, published, now, category=cat)
        if "긴급" in "".join(c.tags):
            self._urgent_sent.add(ev.id)
        msg = Message("breaking", _label(c.tags, c.category), c.core, a.source, 0, published, a.link,
                      event_id=ev.id, category=cat)
        pending[ev.id] = msg
        self._note(a, published, "sent", "sent", msg.label, c.core, ev.id, now)
        return msg

    def _market(self, a: Article, c, published, found: set[str], now: datetime,
                pending: dict[int, Message]) -> Message | None:
        """환율·주식 시황: 아직 안 보낸 항목이 있는 오전 기사만 보낸다."""
        sent = self.market.sent_today(now)
        if found - set(sent):
            if c.category == FOLLOWUP:
                self._note(a, published, "skip", "followup_unsent", core=c.core, now=now)
                return None
            if not self.market.is_morning(published, now):
                self._note(a, published, "skip", "market_hours", "·".join(sorted(found)), c.core, now=now)
                return None
            msg = self._start_event(a, c, published, now, pending)
            self.market.mark(found, c.core, msg.event_id, now)
            return msg
        for core, event_id in {sent[i] for i in found}:  # 같은 주기에 온 다른 언론사의 같은 소식은 "외 N곳"
            if event_id in pending and similarity(c.core, core) >= self.rules["same_event_threshold"]:
                ev = next(e for e in self.events.recent(now) if e.id == event_id)
                if a.source not in ev.sources:
                    ev.sources.append(a.source)
                    pending[event_id].others = len(ev.sources) - 1
                    self.events.save(ev, now)
                self._note(a, published, "skip", "grouped", f"대표: {pending[event_id].source}", c.core, event_id, now)
                return None
        first = sent[sorted(found)[0]][0]
        self._note(a, published, "skip", "market_daily", f"보낸 속보: {first}", c.core, now=now)
        return None

    def process(self, articles: list[Article], now: datetime | None = None) -> list[Message]:
        now = now or datetime.now().astimezone()
        accepted = []
        for a in articles:
            c, published, reason, detail = self.check(a, now)
            if reason:
                self._note(a, published, "skip", reason, detail, c.core, now=now)
            else:
                accepted.append((a, c, published))
        # 먼저 나온 기사가 대표가 되도록 발행 시각, 출처 우선순위 순으로 처리
        accepted.sort(key=lambda x: (x[2], x[0].priority))

        messages: list[Message] = []
        pending: dict[int, Message] = {}  # 이번 주기에 새로 만든 [속보] (외 N곳 집계용)
        for a, c, published in accepted:
            found = market_items(c.core) if self.market else set()
            if found and c.category != CORRECTION:  # 이미 보낸 시황의 정정은 아래에서 평소대로 보낸다
                msg = self._market(a, c, published, found, now, pending)
                if msg:
                    messages.append(msg)
                continue
            ev, _ = self.events.find(c.core, now, followup=c.is_followup or c.category in (CORRECTION, FOLLOWUP))
            if ev is not None and found and guard.unsent_close(c.core, ev.sent_cores):
                ev = None  # 보내지 않은 마감 기사의 정정을 아침에 보낸 시황의 정정으로 보내지 않는다
            if ev is None:
                if c.category in (CORRECTION, FOLLOWUP):
                    self._note(a, published, "skip", "followup_unsent", core=c.core, now=now)
                    continue  # 보낸 적 없는 사건의 정정·(종합)은 속보로 보내지 않는다
                messages.append(self._start_event(a, c, published, now, pending))
                continue

            if a.source not in ev.sources:
                ev.sources.append(a.source)
                if ev.id in pending:
                    pending[ev.id].others = len(ev.sources) - 1

            by = "AI 판단" if self.events.last_by_ai else "제목 비교"
            sent_before = f"{by}, 보낸 속보: {ev.sent_cores[0]}"
            new_content = ev.best_match(c.core) < self.rules["new_content_threshold"]
            urgent = "긴급" in "".join(c.tags) and self.events.last_by_ai and ev.id not in self._urgent_sent
            # 정정은 숫자 하나만 바뀌어도 보낸다
            if c.category == CORRECTION and (new_content or ev.has_new_number(c.core)):
                prev = max(ev.sent_cores, key=lambda s: similarity(s, c.core))
                messages.append(Message("correction", "[정정]", c.core, a.source, 0, published, a.link,
                                        previous=prev, event_id=ev.id, category=ev.category))
                ev.sent_cores.append(c.core)
                self._note(a, published, "sent", "sent", "[정정]", c.core, ev.id, now)
            elif c.is_followup and ev.id not in pending:
                if self.has_new_info(ev, c.core):
                    messages.append(Message("followup", "[후속]", c.core, a.source, 0, published, a.link,
                                            event_id=ev.id, category=ev.category))
                    self._note(a, published, "sent", "sent", "[후속]", c.core, ev.id, now)
                    ev.sent_cores.append(c.core)
                else:
                    self._note(a, published, "skip", "no_new_info",
                               ("AI 판단" if self.last_new_info_by_ai else "제목 비교") + f", 보낸 속보: {ev.sent_cores[-1]}",
                               c.core, ev.id, now)
            elif (guard.new_fact(c.core, self._related(ev, c.core, now)) or urgent) and ev.id not in pending:
                # AI가 이미 보낸 소식이라고 해도 사망자 증가·복구·첫 [긴급]은 보낸다
                log.info("가드레일: 꼭 알릴 변화라 보냄 (%s): %s", "긴급" if urgent else "변화", c.core)
                self._urgent_sent.add(ev.id)
                messages.append(Message("followup", "[긴급]" if urgent else "[후속]", c.core, a.source, 0, published,
                                        a.link, event_id=ev.id, category=ev.category))
                self._note(a, published, "sent", "sent", "[긴급]" if urgent else "[후속]", c.core, ev.id, now)
                ev.sent_cores.append(c.core)
            elif ev.id in pending:
                self._note(a, published, "skip", "grouped", f"대표: {pending[ev.id].source}", c.core, ev.id, now)
            else:
                self._note(a, published, "skip", "duplicate", sent_before, c.core, ev.id, now)
            self.events.save(ev, now)
        return messages
