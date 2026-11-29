"""개발자용 코드 질문(7) 테스트. 진짜 레포·Claude 호출 없음 (임시 폴더의 가짜 코드, 가짜 클라이언트)."""
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from app.api import deps
from app.api.main import app
from app.api.routers.policies import code_denied
from app.code_qa import CodeQA, CodeRepo
from app.rag.question_router import QuestionRouter
from bot.mention import user_headers
from shared.config import Settings


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "app/src/main/java/com/x").mkdir(parents=True)
    (tmp_path / "app/src/main/java/com/x/SkipButton.kt").write_text(
        "package com.x\n\nconst val SKIP_DELAY_MS = 3000L\n\nfun showSkip() {\n    delay(SKIP_DELAY_MS)\n}\n")
    (tmp_path / "local.properties").write_text("sdk.dir=/secret\n")
    (tmp_path / "app/google-services.json").write_text('{"api_key": "SECRET"}')
    (tmp_path / "build").mkdir()
    (tmp_path / "build/Gen.kt").write_text("const val SKIP_DELAY_MS = 1L\n")
    return CodeRepo(tmp_path)


# --- 도구 (CodeRepo) ---
def test_paths_stay_inside_repo_and_secrets_are_blocked(repo):
    with pytest.raises(ValueError):
        repo.read_file("../outside.txt")
    with pytest.raises(ValueError):
        repo.read_file("local.properties")
    with pytest.raises(ValueError):
        repo.read_file("app/google-services.json")
    with pytest.raises(ValueError):
        repo.list_dir("build")
    listing = repo.list_dir(".")
    assert "app/" in listing and "local.properties" not in listing and "build" not in listing


def test_search_skips_build_and_secrets_and_supports_glob(repo):
    out = repo.search_code("SKIP_DELAY_MS")
    assert "app/src/main/java/com/x/SkipButton.kt:3:" in out and "build/" not in out
    assert repo.search_code("SECRET") == "결과 없음"            # 비밀 파일은 검색에도 안 나온다
    assert repo.search_code("SKIP_DELAY_MS", glob="*.xml") == "결과 없음"
    assert "SkipButton.kt" in repo.search_code("delay(", glob="*.kt")  # 정규식이 깨지면 글자 그대로


def test_read_file_has_line_numbers_and_window(repo):
    out = repo.read_file("app/src/main/java/com/x/SkipButton.kt", start=3, end=3)
    assert out.splitlines()[1] == "    3 const val SKIP_DELAY_MS = 3000L"
    assert "(3-3/7)" in out and "start=4" in out


# --- 도구 루프 (CodeQA) ---
def _tool(name, **inp):
    return NS(type="tool_use", id=f"tu-{name}", name=name, input=inp)


class _Msgs:
    def __init__(self, turns):
        self.turns, self.calls = list(turns), []

    def create(self, **kw):
        self.calls.append(kw)
        content = self.turns.pop(0) if self.turns else [NS(type="text", text="최종 답")]
        return NS(content=content, usage=NS(input_tokens=1000, output_tokens=100), stop_reason="end_turn")


def test_loop_searches_reads_then_answers_with_files_and_summed_usage(repo):
    msgs = _Msgs([[_tool("search_code", query="SKIP_DELAY_MS")],
                  [_tool("read_file", path="app/src/main/java/com/x/SkipButton.kt")],
                  [NS(type="text", text="3초 뒤 노출 (`SkipButton.kt:3`)")]])
    qa = CodeQA(repo, "k", "m", client=NS(messages=msgs))
    out = qa.answer("스킵 버튼 몇 초 뒤에 나와?")
    assert out.text.startswith("3초 뒤") and out.files == ["app/src/main/java/com/x/SkipButton.kt"]
    assert (out.steps, out.stopped) == (3, None)
    assert out.usage.input_tokens == 3000 and out.usage.feature == "code_qa"
    tool_result = msgs.calls[1]["messages"][2]["content"][0]  # [질문, 도구 호출, 검색 결과, …]
    assert tool_result["type"] == "tool_result" and "SkipButton.kt:3:" in tool_result["content"]


def test_loop_stops_at_step_limit_and_forces_final_answer(repo):
    msgs = _Msgs([[_tool("list_dir")], [_tool("list_dir")], [NS(type="text", text="지금까지 본 걸로는 …")]])
    out = CodeQA(repo, "k", "m", max_steps=3, client=NS(messages=msgs)).answer("구조 알려줘")
    assert msgs.calls[-1]["tool_choice"] == {"type": "none"} and out.stopped == "반복 상한(3회)"
    msgs = _Msgs([[_tool("list_dir")], [NS(type="text", text="끝")]])
    out = CodeQA(repo, "k", "m", max_input_tokens=500, client=NS(messages=msgs)).answer("q")
    assert out.stopped.startswith("입력 토큰 상한") and msgs.calls[-1]["tool_choice"] == {"type": "none"}


def test_blocked_paths_come_back_as_tool_errors_not_exceptions(repo):
    msgs = _Msgs([[_tool("read_file", path="local.properties")], [NS(type="text", text="못 읽음")]])
    out = CodeQA(repo, "k", "m", client=NS(messages=msgs)).answer("sdk 경로?")
    assert out.files == [] and msgs.calls[1]["messages"][-1]["content"][0]["content"].startswith("오류:")


# --- 권한 (API가 다시 확인) ---
def _s(**kw):
    return Settings(_env_file=None, code_role_ids="77", code_channel_ids="500", code_daily_limit=0, **kw)


def test_code_access_needs_dev_channel_and_role():
    assert "개발 채널" in code_denied(_s(), "u", "77", "600")
    assert "개발 채널" in code_denied(_s(), "u", "77", None)
    assert "개발자 역할" in code_denied(_s(), "u", "1,2", "500")
    assert code_denied(_s(), "u", "1,77", "500") is None


class _Router(QuestionRouter):
    def __init__(self):
        pass

    def classify(self, question, context=None, user=None):
        from app.rag.question_router import RouteResult
        return RouteResult("code")


class _FakeQA:
    def answer(self, question, user=None):
        from app.code_qa import CodeAnswer
        return CodeAnswer("3초 (`SkipButton.kt:3`)", ["app/SkipButton.kt"], None, 2)


def test_answers_endpoint_routes_code_questions_with_permission():
    app.dependency_overrides[deps.get_settings] = lambda: _s(code_repo_url="https://github.com/o/r/blob/main")
    app.dependency_overrides[deps.get_question_router] = lambda: _Router()
    app.dependency_overrides[deps.get_code_qa] = lambda: _FakeQA()
    app.dependency_overrides[deps.get_generator] = lambda: None
    app.dependency_overrides[deps.get_retriever] = lambda: None
    app.dependency_overrides[deps.get_discussion_retriever] = lambda: None
    try:
        c = TestClient(app)
        ok = c.post("/policies/answers", json={"question": "스킵 지연 상수 어디?"},
                    headers={"X-User-Roles": "77", "X-Channel-Id": "500"}).json()
        assert ok["route"] == "code" and ok["answer"].startswith("3초")
        assert ok["sources"][0]["url"] == "https://github.com/o/r/blob/main/app/SkipButton.kt"
        no = c.post("/policies/answers", json={"question": "스킵 지연 상수 어디?"},
                    headers={"X-User-Roles": "77", "X-Channel-Id": "999"}).json()
        assert no["route"] == "code" and "개발 채널" in no["answer"] and no["sources"] == []
    finally:
        app.dependency_overrides.clear()


def test_code_enabled_requires_repo_key_and_scopes(tmp_path):
    problems = " ".join(Settings(_env_file=None, code_enabled=True, anthropic_api_key="k").problems("api"))
    assert "CODE_REPO_PATH" in problems and "API_KEY" in problems and "CODE_ROLE_IDS" in problems
    ok = Settings(_env_file=None, code_enabled=True, anthropic_api_key="k", api_key="x", code_repo_path=str(tmp_path),
                  code_role_ids="1", code_channel_ids="2")
    assert not [p for p in ok.problems("api") if "CODE" in p]


# --- 봇 헤더 ---
def test_bot_sends_roles_and_parent_channel():
    thread_msg = NS(author=NS(id=1, roles=[NS(id=10), NS(id=77)]), channel=NS(id=9, parent=NS(id=500)))
    assert user_headers(thread_msg) == {"X-User-Id": "1", "X-User-Roles": "10,77", "X-Channel-Id": "500"}
    dm_like = NS(author=NS(id=1), channel=NS(id=9, parent=None))
    assert user_headers(dm_like) == {"X-User-Id": "1", "X-Channel-Id": "9"}
