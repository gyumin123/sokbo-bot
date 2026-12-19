"""선택 기능: OpenAI 호환 API(BAZE API Gateway, Gemini 등)로 애매한 판단을 보강한다.

.env 설정 (없으면 이 기능은 꺼지고 기존 규칙만 쓴다)
  LLM_BASE_URL=https://api.baze.co/v1/gateway   (BAZE 예시. POST {LLM_BASE_URL}/chat/completions/ 로 호출)
  LLM_API_KEY=...
  LLM_MODEL=작고-싼-모델-ID
  LLM_DAILY_LIMIT=300               (하루 최대 호출 수, 크레딧 보호)

실패·한도 초과·응답 이상이면 None을 돌려주고, 호출한 쪽은 기존 규칙으로 판단한다.
연속 실패하면 10분간 호출을 쉬어 봇이 느려지지 않게 한다.
"""

import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import date

log = logging.getLogger("sokbo.llm")

SAME_EVENT_PROMPT = (
    "두 뉴스 제목이 같은 사건(같은 사실·발표·사고)을 다루는지 판단하라. "
    "같은 주제라도 다른 발표·다른 발언·다른 단계의 소식이면 다른 사건이다. "
    '반드시 JSON 한 줄로만 답하라: {"same": true} 또는 {"same": false}'
)

NEW_INFO_PROMPT = (
    "이미 보낸 속보 제목들과, 같은 사건의 새 기사 제목이 주어진다. "
    "독자에게 알림을 한 번 더 보낼 만큼 상황이 크게 달라졌는지 엄격하게 판단하라. "
    "true인 예: 사망·부상·실종자 수가 늘거나 바뀜, 구속·체포·선고·확정·가결·해제·수습처럼 단계가 바뀜, "
    "원인이나 용의자가 새로 밝혀짐, 정부·당사자의 새로운 중대 결정. "
    "false인 예: 같은 내용을 말만 바꾼 것, 이미 보낸 내용의 일부나 요약, 같은 수치를 다르게 표현한 것, "
    "세부 내역·배경·나이·장소 설명을 덧붙인 것(예: 당첨자 수를 보낸 뒤 자동·수동 구분), "
    "반응·논평·소감·전망을 덧붙인 것, 비슷한 일을 하는 곳이 하나 더 늘어난 것. "
    "애매하면 false로 답하라. "
    '반드시 JSON 한 줄로만 답하라: {"new": true} 또는 {"new": false}'
)

ALREADY_SENT_PROMPT = (
    "최근에 보낸 속보 목록(번호: 제목)과 새 속보 제목이 주어진다. "
    "새 제목의 핵심 소식이 목록에 이미 담겨 있으면 그 번호를, 아니면 0을 답하라. "
    "번호를 답할 예: 표현·언론사·인용한 사람만 다르고 같은 소식, 이미 보낸 소식의 일부나 요약, "
    "같은 행사·사건의 소요 시간·장소·분위기·절차 같은 곁가지 설명. "
    "0을 답할 예: 같은 인물이나 행사라도 주제가 다른 새 발표·결정·발언, 다른 사건, "
    "사상자 수가 바뀌거나 단계가 넘어간 새 상황, 전보다 훨씬 강한 경고·위협·조치, "
    "서로 다른 지수·종목·기관의 결과(예: 코스피와 코스닥). "
    '반드시 JSON 한 줄로만 답하라: {"same": 번호}'
)


class LLMClient:
    def __init__(self, base_url: str, api_key: str, model: str, daily_limit: int = 300, timeout: float = 15.0):
        self.url = base_url.rstrip("/") + "/chat/completions"
        if "baze.co" in base_url:
            self.url += "/"  # BAZE 문서의 경로는 끝에 / 가 붙는다
        self.api_key, self.model = api_key, model
        self.daily_limit, self.timeout = daily_limit, timeout
        self._day, self._count = date.today(), 0
        self._fail, self._paused_until = 0, 0.0
        self.examples = None  # 선택: purpose → 사용자가 신고한 사례 목록 (Journal.examples). 지시문 끝에 붙인다

    def _with_examples(self, prompt: str, purpose: str) -> str:
        if not self.examples:
            return prompt
        try:
            cases = self.examples(purpose)
        except Exception as e:  # 신고 사례를 못 읽어도 판단은 계속한다
            log.warning("오판 신고 사례 읽기 실패: %s", e)
            return prompt
        if not cases:
            return prompt
        return prompt + "\n\n사용자가 봇의 판단을 바로잡은 최근 사례다. 비슷한 경우 이 기준을 따르라:\n" + \
            "\n".join(f"- {c}" for c in cases)

    @classmethod
    def from_env(cls) -> "LLMClient | None":
        base, key, model = (os.environ.get(k, "").strip() for k in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"))
        if not (base and key and model):
            return None
        return cls(base, key, model, int(os.environ.get("LLM_DAILY_LIMIT", "300")))

    def _allowed(self) -> bool:
        if date.today() != self._day:
            self._day, self._count = date.today(), 0
        return self._count < self.daily_limit and time.time() >= self._paused_until

    def _post(self, body: dict) -> dict:
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            # 끝 / 유무가 다른 서버를 위해 한 번만 바꿔서 다시 시도하고, 성공하면 그 주소를 계속 쓴다
            if e.code in (301, 307, 308, 404, 405):
                alt = self.url[:-1] if self.url.endswith("/") else self.url + "/"
                req2 = urllib.request.Request(alt, data=req.data, headers=dict(req.header_items()))
                with urllib.request.urlopen(req2, timeout=self.timeout) as resp:
                    self.url = alt
                    return json.load(resp)
            raise

    def chat(self, system: str, user: str, max_tokens: int = 20) -> str | None:
        if not self._allowed():
            return None
        self._count += 1
        try:
            data = self._post({"model": self.model, "temperature": 0, "max_tokens": max_tokens,
                               "messages": [{"role": "system", "content": system},
                                            {"role": "user", "content": user}]})
            self._fail = 0
            return data["choices"][0]["message"]["content"]
        except Exception as e:
            self._fail += 1
            if self._fail >= 3:
                self._paused_until = time.time() + 600
                log.warning("LLM 연속 실패, 10분간 규칙만 사용: %s", e)
            else:
                log.warning("LLM 호출 실패: %s", e)
            return None

    def same_event(self, a: str, b: str) -> bool | None:
        return self._ask_bool(SAME_EVENT_PROMPT, f"제목1: {a}\n제목2: {b}", "same")

    def has_new_info(self, core: str, sent: list[str]) -> bool | None:
        """새 제목에 이미 보낸 제목들에 없는 새 사실이 있는지. 판단하지 못하면 None."""
        lines = "\n".join(f"- {s}" for s in sent)
        return self._ask_bool(self._with_examples(NEW_INFO_PROMPT, "new_info"), f"이미 보낸 제목:\n{lines}\n\n새 제목: {core}", "new")

    def already_sent(self, core: str, sent: list[str]) -> int | None:
        """새 속보의 소식이 이미 담긴 제목의 순번(1부터). 없으면 0, 판단하지 못하면 None."""
        lines = "\n".join(f"{i}: {s}" for i, s in enumerate(sent, 1))
        n = self._ask(self._with_examples(ALREADY_SENT_PROMPT, "already_sent"), f"보낸 속보:\n{lines}\n\n새 속보: {core}", "same")
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= len(sent):
            return None
        return n

    def _ask_bool(self, prompt: str, user: str, key: str) -> bool | None:
        answer = self._ask(prompt, user, key)
        return None if answer is None else bool(answer)

    def _ask(self, prompt: str, user: str, key: str):
        # 답은 짧지만, 생각 과정도 토큰으로 세는 모델은 한도가 작으면 빈 답을 준다
        out = self.chat(prompt, user, max_tokens=300)
        if not out:
            if out is not None:
                log.warning("LLM이 빈 답을 줌 (%s)", key)
            return None
        try:
            start, end = out.index("{"), out.rindex("}") + 1
            return json.loads(out[start:end])[key]
        except (ValueError, KeyError, json.JSONDecodeError):
            log.warning("LLM 응답 해석 실패: %r", out[:80])
            return None
