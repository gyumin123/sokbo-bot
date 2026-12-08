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


class LLMClient:
    def __init__(self, base_url: str, api_key: str, model: str, daily_limit: int = 300, timeout: float = 15.0):
        self.url = base_url.rstrip("/") + "/chat/completions"
        if "baze.co" in base_url:
            self.url += "/"  # BAZE 문서의 경로는 끝에 / 가 붙는다
        self.api_key, self.model = api_key, model
        self.daily_limit, self.timeout = daily_limit, timeout
        self._day, self._count = date.today(), 0
        self._fail, self._paused_until = 0, 0.0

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
        out = self.chat(SAME_EVENT_PROMPT, f"제목1: {a}\n제목2: {b}")
        if not out:
            return None
        try:
            start, end = out.index("{"), out.rindex("}") + 1
            return bool(json.loads(out[start:end])["same"])
        except (ValueError, KeyError, json.JSONDecodeError):
            log.warning("LLM 응답 해석 실패: %r", out[:80])
            return None
