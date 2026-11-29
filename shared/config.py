"""설정 — 봇·API·스크립트가 모두 이 Settings 하나로 .env/환경변수를 읽는다 (ARCHITECTURE_REVIEW A-1).

- 환경변수를 os.environ으로 직접 읽지 않는다. 새 설정은 여기에 필드로 추가한다.
- 우선순위: 환경변수(Docker env_file 포함) > .env 파일 > 기본값.
- 읽을 .env 파일은 ENV_FILE로 바꿀 수 있다 (빈 값 = 파일을 읽지 않음, 테스트용).
- 봇(bot/)·API(app/)·스크립트가 모두 이 모듈을 직접 쓴다 (예전 루트 config.py 재수출 층은 없앴다).
"""
import os
from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _csv(raw: str) -> list[str]:
    return [s.strip() for s in raw.replace("\n", ",").split(",") if s.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=os.environ.get("ENV_FILE", ".env") or None, extra="ignore",
                                      str_strip_whitespace=True)

    # --- 실행 환경 (test | prod) ---
    # 같은 코드를 env 파일만 바꿔 띄운다: test = 개인 노션 사본 + 테스트 디스코드 서버, prod = 팀 노션 + 팀 서버.
    # 시작 알림에 표시되고, prod는 아래 안전장치(워크스페이스·서버 지정)를 필수로 본다.
    app_env: str = "test"
    # 노션 토큰이 속한 워크스페이스 이름. 지정하면 노션 클라이언트를 처음 만들 때 확인하고, 다르면 노션을 쓰지 않는다.
    # test 설정에 팀 토큰이 섞여 팀 노션에 쓰는 사고를 막는다 (app/notion/client.py)
    notion_expected_workspace: str = ""

    # --- 디스코드 봇 ---
    discord_token: str = ""
    # 지정하면 해당 서버에만 슬래시 커맨드를 즉시 등록하고, 다른 서버의 멘션은 무시한다. 비우면 전역 등록(반영까지 시간 걸림)
    guild_id: str = ""
    # 봇 → API 서버 주소
    policy_api_url: str = "http://localhost:8000"
    # 스레드에서 읽어올 최대 메시지 수 / LLM에 넣을 최대 글자 수
    max_messages: int = 500
    max_transcript_chars: int = 100000
    # 요약 응답 최대 토큰. 결정이 많은 긴 스레드는 4096에서 잘려 JSON이 깨진 적이 있음
    summary_max_tokens: int = 8192
    # 승인 버튼 유효 시간(초)
    approval_timeout: int = 900

    # --- 문서 소스 ---
    # "auto": Notion이 설정돼 있으면 Notion, 아니면 data/history.jsonl
    # "notion" | "jsonl" 로 강제 가능
    rag_source: str = "auto"
    data_dir: str = "data"

    # --- Notion (속성 이름·타입은 app/notion/schema.py) ---
    # NOTION_DATA_SOURCE_ID가 비어 있으면 봇은 로컬 JSON에만 저장
    notion_token: str = ""
    notion_data_source_id: str = ""
    notion_database_id: str = ""
    notion_parent_page_id: str = ""   # scripts/setup_notion.py · setup_spec_inbox.py에서만 사용

    # --- 정책서 인덱싱 (EXPERIMENTS 4-1) ---
    # 봇의 NOTION_SPEC_PAGES와 같은 값: "북마크=<페이지 URL/ID>,리뷰=<...>" ("*"는 기본 정책서). 비우면 결정 DB만 인덱싱
    notion_spec_pages: str = ""
    # 정책서를 모아 둔 노션 페이지. 그 아래 페이지(토글·컬럼 안 포함, 손자 페이지는 제외) 중 정책 ID가 있는 것을
    # 자동으로 정책서로 본다: 제목 "[영역-기능] 이름 버전"이면 기획서, 아니면 기준 정책서. 병합이 끝난 기획서는
    # 이 페이지 밖으로 옮기면 빠진다. NOTION_SPEC_PAGES와 같이 쓸 수 있다
    notion_spec_root: str = ""
    spec_index_enabled: bool = True

    # --- 원천 정책서 반영 제안 (spec_reflect.py) ---
    # 반영 제안을 낼 상태(쉼표 구분). 논의중까지 올리면 PM에게 확정 안 된 제안이 쌓인다
    spec_reflect_statuses: str = "최종결정"
    # 반영 제안 댓글에서 멘션할 노션 사용자 ID (PM, 쉼표 구분). 비우면 멘션 없이 댓글만
    notion_pm_user_ids: str = ""
    # 맞는 정책서를 못 찾은 제안을 모으는 페이지. 비우면 디스코드에만 보고
    notion_spec_inbox_page: str = ""
    spec_match_model: str = ""        # 비우면 llm_model
    spec_match_max_tokens: int = 4096

    # --- 임베딩 ---
    # "openai" (가볍고 한국어 품질 좋음) | "local" (무료, sentence-transformers + torch 설치 필요)
    embedding_backend: str = "openai"
    openai_api_key: str = ""
    openai_embedding_model: str = "text-embedding-3-small"
    local_embedding_model: str = "intfloat/multilingual-e5-small"

    # --- 벡터 DB (data/ 는 .gitignore 대상) ---
    chroma_path: str = "data/chroma"
    chroma_collection: str = "policies"

    # --- 검색 ---
    # 이 점수(cosine 유사도) 미만인 결과는 버린다. 결과가 너무 적으면 낮추고, 엉뚱하면 높이기
    rag_min_score: float = 0.3

    # --- 하이브리드 검색: 벡터 + BM25 키워드, RRF 결합 (기본 꺼짐: 평가로 효과를 확인한 뒤 켠다, 4-2) ---
    hybrid_enabled: bool = False

    # --- 리랭킹 (기본 꺼짐: 평가로 효과를 확인한 뒤 켠다) ---
    rerank_enabled: bool = False
    rerank_model: str = "claude-haiku-5-5"
    rerank_candidates: int = 10      # 벡터 검색에서 리랭커로 넘길 후보 수
    rerank_min_relevance: int = 2    # 0~3점 중 이 점수 이상만 남김 (전부 미만이면 거절)
    rerank_min_score: float = 0.2    # 리랭킹 시 벡터 하한선 (후보를 넓게 받기 위해 낮게)

    # --- 멘션 질문 앞단 분류 (EXPERIMENTS 5, app/rag/question_router.py) ---
    # 정책 질문만 검색·답변으로, 잡담·정리 요청·무관한 질문은 짧은 답으로. 평가(scripts.eval_route)로 확인한 뒤 켠다
    route_enabled: bool = False
    route_model: str = "claude-haiku-5-5"

    # --- 정리 안 된 디스코드 논의 (EXPERIMENTS 6, app/discussions.py) ---
    # API: 봇이 보낸 메시지를 쌓고 따로 인덱싱, 정책 문서에서 못 찾은 질문만 여기서 찾는다 ("미정리 논의"로 표시)
    discussion_enabled: bool = False
    # 봇: 메시지를 모을 채널 ID (쉼표 구분, 스레드·포럼 글은 부모 채널 ID). 비우면 아무것도 보내지 않는다
    discussion_channel_ids: str = ""
    discussion_backfill_days: int = 14   # 봇 시작 시 이 기간의 지난 메시지를 한 번 채운다 (0 = 안 함). 보관 기간과는 별개
    # API: 이 기간(작성일 기준)보다 오래된 메시지는 받지 않고, 하루 한 번 파일 정리 때 지운다 (0 = 무기한).
    # 파일 정리는 보관 기간과 상관없이 매일 돌아 디스코드에서 지운 메시지의 원문·수정 전 내용을 파일에서 없앤다
    discussion_retention_days: int = 0
    # 정책 검색 결과가 이 리랭크 점수(0~3) 미만뿐이면 '약함'으로 보고 논의도 같이 찾는다 (3 = 질문에 직접 답하는 문서)
    discussion_weak_score: int = 3
    discussion_k: int = 3                # 논의에서 가져올 스레드 수

    # --- 개발자용 코드 질문 (EXPERIMENTS 7, app/code_qa.py) ---
    # 앱 레포를 API가 직접 미러로 받아(모든 브랜치) 도구로 읽어 답한다. 질문 분류(ROUTE_ENABLED)가 code로 나눈 것만
    code_enabled: bool = False
    code_git_url: str = ""            # 예: git@github.com:<org>/<repo>.git (읽기 전용 deploy key) 또는 https URL
    code_git_ssh_key: str = ""        # deploy key 개인키 파일 경로 (SSH URL일 때)
    code_repo_path: str = ""          # 미러를 둘 곳. 비우면 <DATA_DIR>/code-repo.git
    code_branch: str = ""             # 브랜치를 말하지 않은 질문의 기본 브랜치. 비우면 원격 기본 브랜치
    code_repo_url: str = ""           # 근거 링크용 레포 웹 주소 (예: https://github.com/<org>/<repo>)
    code_user_ids: str = ""           # 쓸 수 있는 개발자의 디스코드 사용자 ID (쉼표)
    code_model: str = ""              # 비우면 CLAUDE_MODEL
    code_max_steps: int = 8           # 도구 호출 반복 상한
    code_max_input_tokens: int = 80000
    code_daily_limit: int = 10        # 사용자별 하루 코드 질문 수 (0 = 무제한)
    code_sync_minutes: int = 30       # 처리기가 모든 브랜치를 fetch 하는 간격 (0 = 시작할 때만)

    # --- 청킹 ---
    chunk_size: int = 800
    chunk_overlap: int = 100

    # --- 답변 생성 (봇과 같은 키/모델 사용) ---
    anthropic_api_key: str = ""
    llm_model: str = Field("claude-sonnet-5-5", validation_alias=AliasChoices("LLM_MODEL", "CLAUDE_MODEL"))
    llm_max_tokens: int = 1500

    # --- API ---
    admin_token: str = "change-me"
    # 정책 조회 API(/policies/*) 인증 키. 비어 있으면 인증 없음(로컬 개발용).
    # 터널 등으로 외부에 공개할 때는 반드시 설정: 키 없이 호출되면 누구나 Claude 비용을 쓰게 된다
    api_key: str = ""

    # --- 사용량 제한 (app/limits.py) ---
    # 사용자별 하루 답변 횟수. LLM을 실제로 부른 답변만 센다 (근거가 없어 거절한 답은 무료라 제외). 0 = 제한 없음
    daily_answer_limit: int = 30
    # 월 예산(USD). 이번 달 전체 비용(요약·리랭크·답변·임베딩)이 기준. 0 = 예산 없음
    monthly_budget_usd: float = 0.0
    budget_alert_ratio: float = 0.8   # 이 비율을 넘으면 알림 (1회)
    budget_hard_stop: bool = True     # 100% 넘으면 답변 차단
    # 알림을 보낼 Discord 웹훅 URL (채널 설정 → 연동 → 웹후크). 비우면 로그만 남김
    budget_alert_webhook_url: str = ""

    # --- 백그라운드 처리기 (app/worker.py, API 프로세스 안) ---
    background_worker_enabled: bool = True
    followup_interval_s: int = 30        # 후속 작업 장부를 확인하는 간격
    periodic_sync_minutes: int = 10      # 주기 재인덱싱 간격 (0 = 끔). 승인 외 변경(노션 직접 수정 등)도 이 안에 반영

    # --- 로그·운영 (shared/logging_setup.py) ---
    log_format: str = "text"          # text | json (서버에서는 json)
    log_level: str = "INFO"
    # 운영 알림(봇 시작 등)을 보낼 Discord 웹훅. 비우면 budget_alert_webhook_url, 그것도 비우면 로그만
    ops_webhook_url: str = ""

    def resolved_ops_webhook_url(self) -> str:
        return self.ops_webhook_url or self.budget_alert_webhook_url

    # --- 토큰 사용량 기록 (app/usage.py) ---
    usage_log_path: str = ""          # 비우면 <data_dir>/usage.jsonl
    usage_log_disabled: bool = False  # 테스트에서 실제 파일에 기록하지 않게
    # 단가: USD / 100만 토큰. 기본값은 작성 시점 공개 가격이라 모델·가격이 바뀌면 다시 확인
    price_llm_input_per_mtok: float = 3.0
    price_llm_output_per_mtok: float = 15.0
    # 리랭커 등에 쓰는 작은 모델(이름에 haiku 포함)
    price_small_llm_input_per_mtok: float = 1.0
    price_small_llm_output_per_mtok: float = 5.0
    price_embed_per_mtok: float = 0.02

    # --- 쉼표 구분 값 ---
    def spec_reflect_status_list(self) -> list[str]:
        return _csv(self.spec_reflect_statuses)

    def pm_user_id_list(self) -> list[str]:
        return _csv(self.notion_pm_user_ids)

    def code_repo_dir(self) -> str:
        return self.code_repo_path or os.path.join(self.data_dir, "code-repo.git")

    def code_users(self) -> set[str]:
        return set(_csv(self.code_user_ids))

    def discussion_channels(self) -> set[int]:
        return {int(x) for x in _csv(self.discussion_channel_ids) if x.isdigit()}

    def spec_pages_by_area(self) -> dict[str, str]:
        """"북마크=<페이지 URL/ID>,리뷰=<...>" → {기능영역: 페이지 값} (봇의 반영 제안용, "*"는 기본 정책서)."""
        out = {}
        for part in _csv(self.notion_spec_pages):
            area, _, page = part.partition("=")
            if area.strip() and page.strip():
                out[area.strip()] = page.strip()
        return out

    def resolved_usage_log_path(self) -> str:
        return self.usage_log_path or os.path.join(self.data_dir, "usage.jsonl")

    # --- 시작 시 점검 ---
    def problems(self, role: str) -> list[str]:
        """role("bot" | "api")로 실행할 때 빠졌거나 위험한 설정. 비어 있으면 OK.
        실행 중에 처음 쓰는 순간 터지는 대신, 시작할 때 한 번에 알려 주려고 둔다."""
        out = []
        if role == "bot":  # 봇은 디스코드 UI만 (A-6): LLM·노션 키는 API에만 있으면 된다
            if not self.discord_token:
                out.append("DISCORD_TOKEN이 비어 있어요.")
            if not self.policy_api_url.startswith(("http://", "https://")):
                out.append(f"POLICY_API_URL이 http(s) 주소가 아니에요 (지금: {self.policy_api_url}).")
        if role == "api" and not self.anthropic_api_key:
            out.append("ANTHROPIC_API_KEY가 비어 있어요 (/정책정리 요약·답변에 필요).")
        if bool(self.notion_token) != bool(self.notion_data_source_id):
            out.append("NOTION_TOKEN과 NOTION_DATA_SOURCE_ID는 둘 다 넣거나 둘 다 비워야 해요.")
        if role == "api" and self.embedding_backend == "openai" and not self.openai_api_key:
            out.append("EMBEDDING_BACKEND=openai인데 OPENAI_API_KEY가 비어 있어요.")
        if self.log_format not in ("text", "json"):
            out.append(f"LOG_FORMAT은 text|json 중 하나여야 해요 (지금: {self.log_format}).")
        if self.rag_source not in ("auto", "notion", "jsonl"):
            out.append(f"RAG_SOURCE는 auto|notion|jsonl 중 하나여야 해요 (지금: {self.rag_source}).")
        if role == "api" and self.code_enabled:
            if not self.code_git_url and not os.path.isdir(self.code_repo_dir()):
                out.append(f"CODE_ENABLED인데 CODE_GIT_URL이 없고 레포({self.code_repo_dir()})도 없어요.")
            if not self.api_key:
                out.append("CODE_ENABLED면 API_KEY가 필요해요 (봇이 보낸 사용자 ID를 믿으려면 봇만 호출할 수 있어야 함).")
            if not self.code_user_ids:
                out.append("CODE_ENABLED면 CODE_USER_IDS(개발자 디스코드 ID)를 지정해야 해요.")
        if self.app_env not in ("test", "prod"):
            out.append(f"APP_ENV는 test|prod 중 하나여야 해요 (지금: {self.app_env}).")
        if self.app_env == "prod":  # 팀 데이터를 다루는 환경은 안전장치를 비워 둔 채 띄우지 않는다
            if role == "api" and self.notion_token and not self.notion_expected_workspace:
                out.append("APP_ENV=prod인데 NOTION_EXPECTED_WORKSPACE가 비어 있어요 (팀 워크스페이스 이름).")
            if role == "bot" and not self.guild_id:
                out.append("APP_ENV=prod인데 GUILD_ID가 비어 있어요 (팀 디스코드 서버 ID).")
        return out

    def warnings(self, role: str = "api") -> list[str]:
        """실행은 되지만 확인이 필요한 설정. 관리자 토큰은 API만 쓴다 (A-6 이후 봇은 관리자 API를 부르지 않는다)."""
        out = []
        if role == "api" and self.admin_token == "change-me":
            out.append("ADMIN_TOKEN이 기본값(change-me)이에요. 외부에 열기 전에 바꿔 주세요.")
        if role == "api" and self.app_env == "test" and self.notion_token and not self.notion_expected_workspace:
            out.append("NOTION_EXPECTED_WORKSPACE가 비어 있어 노션 워크스페이스 확인을 건너뛰어요 "
                       "(test 설정에 팀 토큰이 섞이면 팀 노션에 써요).")
        return out

    def handles_guild(self, guild_id: int | None) -> bool:
        """봇이 이 서버의 메시지를 처리하나. GUILD_ID를 지정했으면 그 서버만 (DM은 서버가 없어 처리)."""
        return not self.guild_id or guild_id is None or str(guild_id) == self.guild_id

    def resolved_source(self) -> str:
        if self.rag_source != "auto":
            return self.rag_source
        return "notion" if (self.notion_token and self.notion_data_source_id) else "jsonl"


@lru_cache
def get_settings() -> Settings:
    return Settings()
