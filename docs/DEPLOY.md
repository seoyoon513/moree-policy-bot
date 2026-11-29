# 서버 배포 (Docker Compose)

구성: 클라우드 VM 1대 위에 컨테이너 2개.

```
인터넷 ──(공개 IP)── [VM: Ubuntu]
                      ├─ docker network (compose 기본 네트워크)
                      │   ├─ api  : uvicorn :8000  ← 호스트의 127.0.0.1:8000 에만 연결
                      │   └─ bot  : python -m bot  → http://api:8000 (내부 DNS)
                      │                             → Discord Gateway (나가는 WebSocket)
                      └─ ./data  (볼륨: chroma 인덱스, history.jsonl, usage.jsonl)
```
들어오는 포트는 **SSH(22)만** 열면 된다. 봇은 디스코드로 나가는 연결만 쓰고, API는 봇만 부르기 때문.

## 0. 로컬에서 먼저 확인 (Mac)
```bash
# Docker Desktop 설치 후
docker compose up --build        # 포그라운드로 띄워 로그 확인
curl localhost:8000/health
docker compose down
```

## 0-1. test / prod 환경 분리

같은 코드를 env 파일만 바꿔 띄운다. 기능 브랜치는 test에서 확인한 뒤 머지하고, 서버는 prod로 띄운다.

| | test | prod |
|---|---|---|
| 비밀값·ID 파일 | `.env.test` (팀원과 공유 가능한 test 키) | `.env.prod` (서버에만) |
| 노션 | 개인 워크스페이스의 DB·정책서 사본 | 팀 워크스페이스 |
| 디스코드 | **테스트용 봇 앱** + 테스트 서버 | 팀 봇 앱 + 팀 서버 |
| compose 변수 | `compose/test.env` (프로젝트 `policy-bot-test`, `./data-test`, 8001, 이미지 `:test`) | `compose/prod.env` (`policy-bot`, `./data`, 8000, `:latest`) |

```bash
cp .env.example .env.test        # 값 채우기: APP_ENV=test, NOTION_EXPECTED_WORKSPACE=<개인 워크스페이스 이름>, 테스트 서버 GUILD_ID …
docker compose --env-file compose/test.env up -d --build
docker compose --env-file compose/test.env logs -f bot
# 로컬 실행: ENV_FILE=.env.test uvicorn app.api.main:app --port 8001  /  ENV_FILE=.env.test python -m bot
```

안전장치 (잘못된 env 파일로 띄웠을 때)
- **노션**: `NOTION_EXPECTED_WORKSPACE`를 넣으면 노션 클라이언트를 만들 때마다 토큰의 워크스페이스 이름을 확인하고, 다르면 노션을 쓰지 않는다. API 시작 시 미리 확인해 운영 알림을 보낸다. 실패한 후속 작업은 재시도 없이 포기(dead) + 알림 → env를 고치고 `python -m scripts.outbox retry`.
- **디스코드**: `GUILD_ID` 밖의 서버 멘션은 무시하고, 그런 서버에 들어가 있으면 시작 알림에 경고. 시작 알림에 `[test]`/`[prod]`가 붙는다.
- **prod 필수값**: `APP_ENV=prod`인데 `NOTION_EXPECTED_WORKSPACE`(API)나 `GUILD_ID`(봇)가 비어 있으면 시작 로그에 설정 문제로 남긴다.
- test와 prod는 **디스코드 봇 앱(토큰)부터 따로** 만든다. 같은 토큰으로 두 곳에서 띄우면 둘 다 접속해 멘션에 두 번 답하고, 슬래시 커맨드 등록이 서로 덮인다.
- `.env.*`(예시 제외)와 `data-test/`는 git·Docker 이미지에서 모두 제외된다.

## 1. VM 만들기
- AWS EC2 / Lightsail, GCP, Oracle Cloud 무료 티어 등 아무거나. Ubuntu 24.04, 메모리 **2GB 이상**(chromadb + 빌드).
- 보안 그룹(방화벽) 인바운드: `22/tcp` 내 IP만. 8000은 열지 않는다.
- 키 페어(.pem) 받아 두기.

## 2. 접속 + Docker 설치
```bash
ssh -i ~/keys/policy-bot.pem ubuntu@<공개IP>
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && exit     # 다시 접속하면 sudo 없이 docker 사용
```

## 3. 코드와 비밀값 올리기
```bash
git clone https://github.com/seoyoon513/moree-policy-bot.git policy-bot && cd policy-bot
# .env 는 git에 없으므로 내 Mac에서 복사
#   (Mac 터미널) scp -i ~/keys/policy-bot.pem ~/policy-bot/.env ubuntu@<공개IP>:~/policy-bot/.env
chmod 600 .env
mkdir -p data
```
Mac의 기존 인덱스/히스토리를 가져가려면 `scp -r ~/policy-bot/data ubuntu@<공개IP>:~/policy-bot/`.
안 가져가면 4번 후 재인덱싱한다 (Notion이 원본이라 다시 만들 수 있음).

## 4. 실행
```bash
docker compose up -d --build
docker compose ps                 # api 가 (healthy) 인지 확인
docker compose logs -f bot        # "길드 ...에 커맨드 2개 등록" 확인
```
처음 한 번 인덱스 생성:
```bash
curl -X POST localhost:8000/admin/sync-jobs \
  -H "X-Admin-Token: $(grep ^ADMIN_TOKEN .env | cut -d= -f2)" \
  -H "Content-Type: application/json" -d '{}'
```

> ⚠️ **로컬 봇은 꺼 두기.** 같은 토큰으로 Mac과 서버에서 동시에 봇을 띄우면 명령이 두 번 처리된다.

## 5. 업데이트 배포
```bash
cd ~/policy-bot && git pull && docker compose up -d --build
```

## 6. 운영 명령
| 하고 싶은 것 | 명령 |
|---|---|
| 상태 | `docker compose ps` |
| 로그 | `docker compose logs -f --tail=100 api` (서버는 JSON 한 줄 로그, 컨테이너당 최대 30MB로 회전) |
| 요청 하나 따라가기 | `docker compose logs api bot \| grep s-1a2b3c4d` — 봇이 요청마다 만든 `request_id`가 API 로그·`usage.jsonl`에도 남는다 |
| 상태 한눈에 | `curl -s localhost:8000/health` — `status`가 `degraded`면 `problems`에 이유 (설정 문제·동기화 실패·후속 작업 포기/지연·원장 깨진 줄) |
| 노션 저장 대기·실패 보기 | `docker compose exec api python -m scripts.outbox list` — 처리기가 30초마다 자동으로 다시 시도한다 |
| 지금 바로 다시 시도 | `docker compose exec api python -m scripts.outbox retry` (`--key <작업키>`, 포기한 것까지 `--include-dead`) |
| 원장 ↔ 노션 대조 | `docker compose exec api python -m scripts.reconcile` — 보고만. 노션에 없는 기록만 만들려면 `--fix-missing` |
| 자원 사용량 | `docker stats --no-stream` — compose의 `mem_limit`(api 1g · bot 512m)에 가까우면 조정 |
| 컨테이너 안에 들어가기 | `docker compose exec api bash` |
| 평가 돌리기 | `docker compose exec api python -m scripts.eval_rag --sweep` |
| 토큰 사용량 | `curl -s localhost:8000/admin/usage?days=7 -H "X-Admin-Token: ..."` |
| 재시작 | `docker compose restart bot` |
| 전부 내리기 (데이터는 유지) | `docker compose down` |

## 7. 내 Mac에서 서버 API 문서(/docs) 보기
포트를 열지 않고 SSH 터널로:
```bash
ssh -i ~/keys/policy-bot.pem -L 8000:127.0.0.1:8000 ubuntu@<공개IP>
# 브라우저에서 http://localhost:8000/docs
```

## 8. 개발자용 코드 질문 (선택)
봇이 앱 레포를 읽어 "이 상수 어디 있어?", "release/1.4.0에서는 어때?" 같은 질문에 답하게 하려면 (EXPERIMENTS 7):
1. 서버에서 **읽기 전용 deploy key** 만들기: `ssh-keygen -t ed25519 -f ~/policy-bot/secrets/code_deploy_key -N ""`
   → GitHub 앱 레포 Settings → Deploy keys에 `.pub` 등록 (**Allow write access 끔**)
2. compose api 서비스에 키를 읽기 전용으로 마운트: `- ./secrets/code_deploy_key:/app/secrets/code_deploy_key:ro`
   (키 파일 권한 600, 컨테이너 사용자 uid 1000이 읽을 수 있게)
3. env:
   - `ROUTE_ENABLED=true` (질문 분류가 code로 나눠야 동작), `CODE_ENABLED=true`, `API_KEY`
   - `CODE_GIT_URL=git@github.com:<org>/<repo>.git`, `CODE_GIT_SSH_KEY=/app/secrets/code_deploy_key`
   - `CODE_USER_IDS` (개발자 디스코드 ID, 쉼표), 필요하면 `CODE_BRANCH`(기본: 원격 기본 브랜치), `CODE_REPO_URL`(근거 링크)
4. API가 처음에 `git clone --mirror`로 `<DATA_DIR>/code-repo.git`에 받고, `CODE_SYNC_MINUTES`(30)마다 모든 브랜치를
   `fetch --prune` 한다. 체크아웃은 하지 않고 `git grep`/`git show`로 브랜치를 골라 읽는다
- 개발자 ID는 봇이 헤더로 보내고 API가 목록과 대조한다. 그래서 API_KEY 없이 API를 열어 두면 안 된다 (시작 점검이 막음)
- 채널은 가리지 않는다. 답은 질문한 채널에 그대로 올라가므로 그 채널의 다른 사람(비개발자 포함)도 코드 일부를 보게 된다
- `local.properties`·keystore·`google-services.json`·`.env`·빌드 산출물은 도구가 목록·검색·읽기 모두 하지 않는다 (`app/code_qa.py`)
- 비용: 질문 1개에 도구 호출 여러 번 (실측 4단계, 입력 1.2만 토큰, $0.06, 11초) → `CODE_DAILY_LIMIT`로 사용자별 제한

## 트러블슈팅
| 증상 | 확인 |
|---|---|
| bot이 계속 재시작 | `docker compose logs bot` — 시작할 때 "설정을 확인해 주세요" 아래에 빠진 값이 나온다 |
| 컨테이너가 `OOMKilled` | `docker inspect <컨테이너> \| grep OOM` → compose `mem_limit`을 올리거나 VM 메모리 확인 |
| `/health`가 `degraded` | `problems` 확인. 동기화 실패면 `docker compose logs api \| grep 동기화`, 3회 연속 실패 시 운영 웹훅으로 알림 |
| `정책 API 서버(http://api:8000)에 연결할 수 없어요` | `docker compose ps`로 api healthy인지. A-6 이후로 `/정책정리`·승인도 API가 하므로 api가 죽으면 정리도 안 된다 |
| 승인 시 `⌛ 정리 결과가 만료됐어요` | API의 `data/pending/`에 대기 파일이 없음(하루 지나 정리됐거나 다른 DATA_DIR). 다시 `/정책정리` |
| `Permission denied: /app/data/...` | 호스트 `data/` 소유자가 uid 1000이 아님 → `sudo chown -R 1000:1000 data` |
| 빌드 중 멈춤/Killed | 메모리 부족 → 2GB 이상 VM 또는 swap 추가 |
| Mac(M칩)에서 만든 이미지를 서버로 옮겼더니 `exec format error` | CPU 아키텍처 차이(arm64 vs amd64). 서버에서 직접 빌드하면 해결 |
