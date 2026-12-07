# 속보 봇 (sokbo-bot)

국내 언론사 RSS와 네이버 뉴스 검색 API로 기사를 모아, 속보를 카카오톡 오픈채팅방에 보내는 프로그램입니다.

- 2단계 (완료): 기사 수집기 (RSS 8곳 + 네이버 뉴스 검색 API 보충, 중복 제거)
- 3단계 (완료): 속보 판별과 발송문 생성 (말머리 규칙, 사건 묶기, 정정·후속, 3시간 컷)
- 4단계: 카카오톡 봇 API 발송, GCP 상시 실행

파이썬 3.10 이상, 표준 라이브러리만 사용합니다 (설치할 패키지 없음).

## GCP 서버에서 처음 실행하기

```bash
# 1. 폴더를 서버로 복사한 뒤
cd sokbo-bot

# 2. 테스트 (네트워크 없이 샘플로 확인)
python3 -m unittest discover -s tests

# 3. RSS 주소가 실제로 받아지는지 점검
python3 check_feeds.py

# 4. 한 번 수집해 보기
python3 main.py --once
```

`check_feeds.py`에서 FAIL이 나온 언론사는 `feeds.json`에서 주소를 고치거나 지우면 됩니다.

## 네이버 뉴스 검색 API (선택)

RSS가 없는 언론사의 속보를 보충합니다. 네이버 클라우드 NAVER API HUB에서 "뉴스(NAVER_SCH_NEWS)" API가 포함된 Application의 키를 `.env`에 넣습니다 (`.env.example` 참고, 하루 25,000회 한도):

```bash
cp .env.example .env
chmod 600 .env
nano .env   # Client ID, Client Secret 입력
```

키가 없으면 네이버 수집은 건너뜁니다. 네이버로 받은 기사도 출처는 원문 링크의 언론사로 표기하고, 언론사를 알 수 없는 기사는 버립니다.

## YTN·KBS·MBC

세 방송사는 자체 RSS가 없어(2026-12-07 확인) 구글 뉴스 RSS 검색으로 해당 언론사의 "속보" 기사만 받습니다.
출처는 각 언론사로 표기하고, 링크는 구글 뉴스를 거쳐 원문으로 연결됩니다.

## 텔레그램 임시 알림 (카카오 승인 전)

1. 텔레그램에서 @BotFather 에게 `/newbot` → 봇 이름 정하고 토큰 받기
2. `.env`에 `TELEGRAM_BOT_TOKEN=토큰` 추가
3. 만든 봇에게 아무 메시지나 보내고 `python3 telegram_setup.py` → 나온 `TELEGRAM_CHAT_ID=...` 줄을 `.env`에 추가
4. `python3 telegram_setup.py --test` 로 시험 발송 확인 후 `sudo systemctl restart sokbo-bot`

키가 없으면 텔레그램 발송은 자동으로 건너뜁니다.

## LLM 보조 판단 (선택)

같은 사건인지 규칙 점수가 애매할 때(0.15~0.3)만 OpenAI 호환 API에 물어봅니다. `.env`에 `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`을 넣으면 켜지고,
비어 있거나 API가 실패·한도 초과면 규칙만으로 판단합니다. 하루 호출 수는 `LLM_DAILY_LIMIT`(기본 300)로 제한합니다.

## 계속 실행하기

```bash
python3 main.py              # 90초마다 수집, 새 기사만 출력
python3 main.py --interval 60
```

처음 시작할 때 이미 올라와 있던 기사는 기록만 하고 출력하지 않습니다.

## 서버 상시 실행과 자동 업데이트 (systemd)

```bash
cd ~/sokbo-bot && sudo bash deploy/install.sh
```

- `sokbo-bot.service`: 봇을 24시간 실행합니다 (메모리 200MB·CPU 30% 제한, 낮은 우선순위).
- `sokbo-update.timer`: 5분마다 GitHub `main`을 확인해 새 커밋이 있으면 받고, 테스트가 통과할 때만 봇을 재시작합니다. 실패하면 이전 버전으로 되돌립니다.
- 로그: `journalctl -u sokbo-bot -f`, 업데이트 기록: `journalctl -u sokbo-update`
- 멈추기: `sudo systemctl stop sokbo-bot sokbo-update.timer`

## 판별 규칙 요약 (feeds.json의 "rules"로 조정)

| 말머리 | 처리 |
|---|---|
| [속보] [긴급] [1보] [2보] [2신] | 발송. 같은 사건의 첫 기사는 [속보], 새 내용이 있는 후속은 [후속] |
| (종합) [종합2보] [상보] | 이미 보낸 사건의 후속일 때만 [후속]. 단독으로는 보내지 않음 (일반 기사에도 (종합)이 매우 많이 붙기 때문) |
| [전문] | 발송 |
| [단독] [특종] | 기본은 안 보냄 (중요도를 자동 판단할 수 없음). 보내려면 `conditional_send`에 추가 |
| [특징주] [공시] [마감시황] | 기본은 안 보냄. 증시 채널이면 `conditional_send`에 추가 |
| [정정] [1보 정정] [바로잡습니다] | 이미 보낸 사건이면 [정정] + 바뀐 내용 |
| [포토] [영상] [사설] 등 제외 목록, 말머리 없음 | 안 보냄 |

- 발행 3시간이 지난 기사는 보내지 않습니다 (`max_age_hours`).
- 같은 사건이 여러 언론사에서 오면 가장 먼저 나온 기사가 대표이고 나머지는 "외 N곳"으로 셉니다.
- 보낸 메시지는 `outbox.log`에도 남습니다.

## 파일 구성

| 파일 | 역할 |
|---|---|
| `feeds.json` | 수집할 RSS 목록과 언론사 우선순위 |
| `sokbo/rss.py` | RSS·Atom 받기와 해석, 시각은 KST로 통일 |
| `sokbo/naver.py` | 네이버 뉴스 검색 API, 도메인으로 언론사 찾기 |
| `sokbo/store.py` | SQLite로 이미 본 기사 기록 (7일 보관) |
| `sokbo/collector.py` | 모든 피드를 병렬로 돌며 새 기사 모으기 |
| `sokbo/classify.py` | 말머리 인식·분류 (지침 3장) |
| `sokbo/events.py` | 같은 사건 묶기 (제목 유사도) |
| `sokbo/pipeline.py` | 속보 판별과 발송문 생성 (지침 4·5장) |
| `sokbo/senders.py` | 발송 채널 (화면, 파일, 카카오톡은 4단계) |
| `check_feeds.py` | 피드 주소 점검 |
| `main.py` | 실행 진입점 |
