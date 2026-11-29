"""개발자용 코드 질문(7) 테스트. 진짜 레포·Claude 호출 없음 — 임시 git 레포(가짜 코드, 브랜치 2개)를
운영과 같은 방식(git clone --mirror)으로 받아 쓴다. 가짜 클라이언트로 도구 루프를 돌린다."""
import subprocess
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from app.api import deps
from app.api.main import app
from app.api.routers.policies import code_denied
from app.code_qa import CodeQA, CodeRepo
from app.rag.question_router import QuestionRouter
from shared.config import Settings

SKIP = "app/src/main/java/com/x/SkipButton.kt"


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


def _commit(src, files: dict, msg: str):
    for path, text in files.items():
        (src / path).parent.mkdir(parents=True, exist_ok=True)
        (src / path).write_text(text)
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", msg)


@pytest.fixture
def git_repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", "-b", "develop")
    _commit(src, {SKIP: "package com.x\n\nconst val SKIP_DELAY_MS = 3000L\n\nfun showSkip() {\n    delay(SKIP_DELAY_MS)\n}\n",
                  "local.properties": "sdk.dir=/secret\n", "app/google-services.json": '{"api_key": "SECRET"}',
                  "build/Gen.kt": "const val SKIP_DELAY_MS = 1L\n", "app/src/main/res/strings.xml": "<s>스킵</s>\n"},
            "init")
    _git(src, "checkout", "-q", "-b", "release/1.4.0")
    _commit(src, {SKIP: "package com.x\n\nconst val SKIP_DELAY_MS = 5000L\n"}, "release")
    _git(src, "checkout", "-q", "develop")
    repo = CodeRepo(tmp_path / "mirror.git", git_url=str(src))
    assert repo.sync() == "cloned"
    return repo, src


# --- 레포 받기·브랜치 ---
def test_mirror_has_all_branches_and_default(git_repo):
    repo, _ = git_repo
    assert repo.branches() == ["develop", "release/1.4.0"] and repo.default_branch() == "develop"
    assert CodeRepo(repo.path, default_branch="release/1.4.0").default_branch() == "release/1.4.0"


def test_search_reads_the_branch_asked_for(git_repo):
    repo, _ = git_repo
    assert f"{SKIP}:3:const val SKIP_DELAY_MS = 3000L" in repo.search_code("SKIP_DELAY_MS")
    out = repo.search_code("SKIP_DELAY_MS", branch="release/1.4.0")
    assert out.startswith("[release/1.4.0]") and "5000L" in out and "3000L" not in out


def test_unknown_or_option_like_branch_is_rejected(git_repo):
    repo, _ = git_repo
    for bad in ("feature/없음", "--output=/tmp/x", "HEAD~1"):
        with pytest.raises(ValueError):
            repo.search_code("x", branch=bad)


def test_fetch_picks_up_new_commits_and_deleted_branches(git_repo):
    repo, src = git_repo
    _commit(src, {"app/New.kt": "val NEW_FLAG = true\n"}, "new")
    _git(src, "branch", "-D", "release/1.4.0")
    assert repo.sync() == "fetched"
    assert "app/New.kt:1:" in repo.search_code("NEW_FLAG") and repo.branches() == ["develop"]


def test_sync_without_repo_or_url_explains(tmp_path):
    with pytest.raises(ValueError, match="CODE_GIT_URL"):
        CodeRepo(tmp_path / "none.git").sync()


# --- 막는 것 ---
def test_paths_stay_inside_repo_and_secrets_and_build_are_blocked(git_repo):
    repo, _ = git_repo
    for path in ("../outside.kt", "local.properties", "app/google-services.json", "build/Gen.kt"):
        with pytest.raises(ValueError):
            repo.read_file(path)
    with pytest.raises(ValueError):
        repo.list_dir("build")
    root = repo.list_dir("")
    assert "app/" in root and "local.properties" not in root and "build" not in root
    out = repo.search_code("SKIP_DELAY_MS")
    assert "build/" not in out and "1L" not in out
    assert repo.search_code("SECRET").endswith("결과 없음")          # 비밀 파일은 검색에도 안 나온다


def test_glob_and_broken_regex(git_repo):
    repo, _ = git_repo
    assert repo.search_code("SKIP_DELAY_MS", glob="*.xml").endswith("결과 없음")
    assert "strings.xml" in repo.search_code("스킵", glob="*.xml")
    assert "SkipButton.kt" in repo.search_code("delay(", glob="*.kt")  # 정규식이 깨지면 글자 그대로


def test_read_file_has_branch_line_numbers_and_window(git_repo):
    repo, _ = git_repo
    out = repo.read_file(SKIP, start=3, end=3)
    assert out.splitlines()[0] == f"[develop] {SKIP} (3-3/7)" and out.splitlines()[1] == "    3 const val SKIP_DELAY_MS = 3000L"
    assert "start=4" in out
    assert "5000L" in repo.read_file(SKIP, branch="release/1.4.0")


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


def test_loop_searches_reads_then_answers_with_files_and_summed_usage(git_repo):
    repo, _ = git_repo
    msgs = _Msgs([[_tool("list_branches")],
                  [_tool("search_code", query="SKIP_DELAY_MS", branch="release/1.4.0")],
                  [_tool("read_file", path=SKIP, branch="release/1.4.0")],
                  [NS(type="text", text="브랜치: release/1.4.0\n5초 뒤 노출 (`SkipButton.kt:3`)")]])
    qa = CodeQA(repo, "k", "m", client=NS(messages=msgs))
    out = qa.answer("1.4.0에서 스킵 버튼 몇 초 뒤에 나와?")
    assert "5초 뒤" in out.text and out.files == [("release/1.4.0", SKIP)]
    assert (out.steps, out.stopped) == (4, None)
    assert out.usage.input_tokens == 4000 and out.usage.feature == "code_qa"
    branches, search = (msgs.calls[3]["messages"][i]["content"][0]["content"] for i in (2, 4))  # [질문, 호출, 결과, …]
    assert "기본 브랜치: develop" in branches and "release/1.4.0" in branches
    assert "SkipButton.kt:3:const val SKIP_DELAY_MS = 5000L" in search


def test_loop_stops_at_step_limit_and_forces_final_answer(git_repo):
    repo, _ = git_repo
    msgs = _Msgs([[_tool("list_dir")], [_tool("list_dir")], [NS(type="text", text="지금까지 본 걸로는 …")]])
    out = CodeQA(repo, "k", "m", max_steps=3, client=NS(messages=msgs)).answer("구조 알려줘")
    assert msgs.calls[-1]["tool_choice"] == {"type": "none"} and out.stopped == "반복 상한(3회)"
    msgs = _Msgs([[_tool("list_dir")], [NS(type="text", text="끝")]])
    out = CodeQA(repo, "k", "m", max_input_tokens=500, client=NS(messages=msgs)).answer("q")
    assert out.stopped.startswith("입력 토큰 상한") and msgs.calls[-1]["tool_choice"] == {"type": "none"}


def test_blocked_paths_and_bad_branches_come_back_as_tool_errors(git_repo):
    repo, _ = git_repo
    msgs = _Msgs([[_tool("search_code", query="x", branch="없는브랜치")], [NS(type="text", text="없음")]])
    CodeQA(repo, "k", "m", client=NS(messages=msgs)).answer("q")
    assert msgs.calls[1]["messages"][-1]["content"][0]["content"].startswith("오류: 없는 브랜치")
    msgs = _Msgs([[_tool("read_file", path="local.properties")], [NS(type="text", text="못 읽음")]])
    out = CodeQA(repo, "k", "m", client=NS(messages=msgs)).answer("sdk 경로?")
    assert out.files == [] and msgs.calls[1]["messages"][-1]["content"][0]["content"].startswith("오류:")


# --- 권한: 개발자 디스코드 ID 목록으로만 (채널 무관) ---
def _s(**kw):
    return Settings(_env_file=None, code_user_ids="11,22", **({"code_daily_limit": 0} | kw))


def test_code_access_by_developer_id_only(monkeypatch):
    assert code_denied(_s(), "11") is None and code_denied(_s(), "22") is None
    assert "개발자만" in code_denied(_s(), "33") and "개발자만" in code_denied(_s(), None)
    from app import limits
    monkeypatch.setattr(limits, "code_answers_today", lambda user: 2)
    assert "한도(2회)" in code_denied(_s(code_daily_limit=2), "11")


class _Router(QuestionRouter):
    def __init__(self):
        pass

    def classify(self, question, context=None, user=None):
        from app.rag.question_router import RouteResult
        return RouteResult("code")


class _FakeQA:
    def answer(self, question, user=None):
        from app.code_qa import CodeAnswer
        return CodeAnswer("3초 (`SkipButton.kt:3`)", [("develop", "app/SkipButton.kt")], None, 2)


def test_answers_endpoint_routes_code_questions_with_permission():
    app.dependency_overrides[deps.get_settings] = lambda: _s(code_repo_url="https://github.com/o/r")
    app.dependency_overrides[deps.get_question_router] = lambda: _Router()
    app.dependency_overrides[deps.get_code_qa] = lambda: _FakeQA()
    app.dependency_overrides[deps.get_generator] = lambda: None
    app.dependency_overrides[deps.get_retriever] = lambda: None
    app.dependency_overrides[deps.get_discussion_retriever] = lambda: None
    try:
        c = TestClient(app)
        ok = c.post("/policies/answers", json={"question": "스킵 지연 상수 어디?"}, headers={"X-User-Id": "11"}).json()
        assert ok["route"] == "code" and ok["answer"].startswith("3초")
        assert ok["sources"][0]["url"] == "https://github.com/o/r/blob/develop/app/SkipButton.kt"
        assert ok["sources"][0]["title"] == "app/SkipButton.kt (develop)"
        no = c.post("/policies/answers", json={"question": "스킵 지연 상수 어디?"}, headers={"X-User-Id": "33"}).json()
        assert no["route"] == "code" and "개발자만" in no["answer"] and no["sources"] == []
    finally:
        app.dependency_overrides.clear()


def test_code_enabled_requires_repo_key_and_users(tmp_path):
    problems = " ".join(Settings(_env_file=None, code_enabled=True, anthropic_api_key="k",
                                 data_dir=str(tmp_path)).problems("api"))
    assert "CODE_GIT_URL" in problems and "API_KEY" in problems and "CODE_USER_IDS" in problems
    ok = Settings(_env_file=None, code_enabled=True, anthropic_api_key="k", api_key="x", data_dir=str(tmp_path),
                  code_git_url="git@github.com:o/r.git", code_user_ids="11")
    assert not [p for p in ok.problems("api") if "CODE" in p]
