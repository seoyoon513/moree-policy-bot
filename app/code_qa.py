"""개발자용 코드 질문 (EXPERIMENTS 7) — 앱 레포를 git으로 받아 두고 읽기 전용 도구로 보고 답한다.

- 레포는 API가 직접 받는다: CODE_GIT_URL을 `git clone --mirror`로 CODE_REPO_PATH에 받고, 처리기가
  CODE_SYNC_MINUTES마다 `git fetch --prune`. 미러라서 **모든 브랜치**가 들어오고 체크아웃(작업 폴더)은 없다.
- 도구는 브랜치를 골라 읽는다: `git grep <브랜치>` / `git show <브랜치>:<경로>` / `git ls-tree`.
  브랜치를 말하지 않은 질문은 기본 브랜치(CODE_BRANCH, 비우면 원격 기본 브랜치). 답에는 본 브랜치를 적는다.
- LLM이 GitHub API를 직접 부르지 않는다. 비밀이 들어 있을 수 있는 파일(local.properties·keystore·
  google-services.json·.env 등)과 빌드 산출물은 목록·검색·읽기 모두 막는다. 브랜치 이름은 실제 있는 것만 받는다.
- 도구 호출 루프가 생기는 유일한 곳 → 반복 횟수(CODE_MAX_STEPS)와 누적 입력 토큰(CODE_MAX_INPUT_TOKENS) 상한,
  상한에 닿으면 도구 없이 지금까지 본 것으로 답하게 한다. LLM 호출은 전부 LLMClient(사용량·예산)를 거친다.
- 누가 쓸 수 있는지(개발자 ID)는 API가 확인한다 (app/api/routers/policies.py).
"""
from __future__ import annotations

import fnmatch
import logging
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from app.jsonl import split_lines
from app.llm import LLMClient, text_of
from app.usage import Usage

log = logging.getLogger("policy-api")

# 비밀이 들어 있을 수 있는 파일 — 읽기·검색·목록 모두에서 막는다
BLOCKED = ["local.properties", "*.keystore", "*.jks", "*.p12", "*.pem", "*.key", "google-services.json",
           "GoogleService-Info.plist", ".env", ".env.*", "*secret*", "*credential*", "keystore.properties",
           "signing.properties"]
SKIP_DIRS = {".git", ".gradle", ".idea", "build", "node_modules", ".cxx", "Pods", "DerivedData"}
TEXT_EXT = {".kt", ".kts", ".java", ".xml", ".gradle", ".swift", ".py", ".ts", ".tsx", ".js", ".json", ".md",
            ".toml", ".yml", ".yaml", ".properties", ".pro", ".txt", ".m", ".h"}
MAX_FILE_BYTES = 400_000
READ_MAX_LINES = 120   # 필요한 부분만 읽게 (긴 파일은 start로 이어 읽기)
SEARCH_MAX_HITS = 40
GIT_TIMEOUT = 60
ANSWER_MAX_TOKENS = 900   # 짧게 답하게 하는 상한 (디스코드 한 메시지 안에 들어가게)


def blocked(path: str | PurePosixPath) -> bool:
    name = PurePosixPath(str(path)).name.lower()
    return any(fnmatch.fnmatch(name, pat.lower()) for pat in BLOCKED)


def _skipped(path: str) -> bool:
    return any(part in SKIP_DIRS for part in PurePosixPath(path).parts)


# git grep에서 빼는 경로 (빌드 산출물·비밀 파일)
_EXCLUDES = [f":(exclude,glob)**/{d}/**" for d in sorted(SKIP_DIRS)] + \
            [f":(exclude,glob,icase)**/{pat}" for pat in BLOCKED]


class CodeRepo:
    """git 저장소(미러 또는 일반 clone)를 브랜치 단위로 읽는다. 작업 폴더는 쓰지 않는다."""

    def __init__(self, path: str | Path, default_branch: str = "", git_url: str = "", ssh_key: str = ""):
        self.path = Path(path)
        self.git_url, self.ssh_key = git_url, ssh_key
        self._default = default_branch

    # --- git 실행 ---
    def _env(self) -> dict:
        env = os.environ | {"GIT_TERMINAL_PROMPT": "0"}
        if self.ssh_key:  # 읽기 전용 deploy key
            env["GIT_SSH_COMMAND"] = f"ssh -i {self.ssh_key} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
        return env

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        r = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True, text=True,
                           timeout=GIT_TIMEOUT, env=self._env(), errors="replace")
        if check and r.returncode != 0:
            raise ValueError(f"git {args[0]} 실패: {r.stderr.strip()[:200]}")
        return r

    def sync(self) -> str:
        """없으면 미러로 clone, 있으면 모든 브랜치 fetch (지워진 원격 브랜치는 prune). 처리기가 주기적으로 부른다."""
        if not (self.path / "HEAD").exists() and not (self.path / ".git").exists():
            if not self.git_url:
                raise ValueError(f"레포가 없고 CODE_GIT_URL도 없어요 ({self.path})")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["git", "clone", "--mirror", "--quiet", self.git_url, str(self.path)],
                               capture_output=True, text=True, timeout=600, env=self._env())
            if r.returncode != 0:  # 오류 문구에 토큰이 섞일 수 있어 URL은 남기지 않는다
                raise ValueError(f"clone 실패: {r.stderr.strip().replace(self.git_url, '<CODE_GIT_URL>')[:200]}")
            return "cloned"
        self._git("fetch", "--prune", "--quiet", "origin")
        return "fetched"

    # --- 브랜치 ---
    def branches(self) -> list[str]:
        out = self._git("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes/origin").stdout.split()
        names = {r.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/") for r in out}
        return sorted(n for n in names if n != "HEAD")

    def default_branch(self) -> str:
        if self._default:
            return self._default
        for ref in ("HEAD", "refs/remotes/origin/HEAD"):
            r = self._git("symbolic-ref", "--short", ref, check=False)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip().removeprefix("origin/")
        return "main"

    def _ref(self, branch: str | None) -> tuple[str, str]:
        """브랜치 이름 → (git ref, 이름). 실제 있는 브랜치만 받는다 (옵션처럼 보이는 값·임의 리비전 차단)."""
        name = (branch or "").strip() or self.default_branch()
        for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}"):
            if not name.startswith("-") and self._git("rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0:
                return ref, name
        raise ValueError(f"없는 브랜치예요: {name} (list_branches로 확인)")

    @staticmethod
    def _clean(path: str) -> str:
        p = PurePosixPath((path or "").strip().lstrip("/"))
        if ".." in p.parts:
            raise ValueError("레포 밖 경로는 볼 수 없어요")
        s = "" if str(p) == "." else str(p)
        if s and (_skipped(s) or blocked(s)):
            raise ValueError("볼 수 없는 경로예요 (빌드 산출물이거나 비밀이 있을 수 있는 파일)")
        return s

    # --- 도구 ---
    def list_dir(self, path: str = "", branch: str | None = None) -> str:
        ref, name = self._ref(branch)
        p = self._clean(path)
        r = self._git("ls-tree", f"{ref}:{p}", check=False)
        if r.returncode != 0:
            return f"디렉터리가 아님: {path or '/'} ({name})"
        items = []
        for line in r.stdout.splitlines():
            meta, _, entry = line.partition("\t")
            if entry in SKIP_DIRS or blocked(entry):
                continue
            items.append(f"{entry}/" if meta.split()[1] == "tree" else entry)
        return f"[{name}] {p or '/'}\n" + "\n".join(items[:200]) + ("\n…(200개까지만)" if len(items) > 200 else "")

    def read_file(self, path: str, start: int = 1, end: int | None = None, branch: str | None = None) -> str:
        ref, name = self._ref(branch)
        p = self._clean(path)
        if not p or PurePosixPath(p).suffix not in TEXT_EXT:
            return "텍스트 소스 파일만 읽을 수 있어요"
        size = self._git("cat-file", "-s", f"{ref}:{p}", check=False)
        if size.returncode != 0:
            return f"파일이 아님: {path} ({name})"
        if int(size.stdout.strip() or 0) > MAX_FILE_BYTES:
            return "파일이 너무 커요"
        lines = split_lines(self._git("show", f"{ref}:{p}").stdout)  # git grep -n과 같은 줄 번호 (\n 기준)
        start = max(1, int(start or 1))
        end = min(len(lines), int(end) if end else start + READ_MAX_LINES - 1, start + READ_MAX_LINES - 1)
        body = "\n".join(f"{i:5} {lines[i - 1]}" for i in range(start, end + 1))
        more = f"\n…(총 {len(lines)}줄, 이어서 보려면 start={end + 1})" if end < len(lines) else ""
        return f"[{name}] {p} ({start}-{end}/{len(lines)})\n{body}{more}"

    def search_code(self, query: str, glob: str | None = None, branch: str | None = None) -> str:
        ref, name = self._ref(branch)
        spec = [f":(glob)**/{glob}" if glob and "/" not in glob else f":(glob){glob}"] if glob else []
        base = ["grep", "-n", "-I", "-i", "--max-count=5"]
        r = self._git(*base, "-E", "-e", query, ref, "--", *spec, *_EXCLUDES, check=False)
        if r.returncode == 128:  # 정규식이 깨지면 글자 그대로
            r = self._git(*base, "-F", "-e", query, ref, "--", *spec, *_EXCLUDES, check=False)
        hits = [line.removeprefix(f"{ref}:")[:220] for line in split_lines(r.stdout)]
        hits = [h for h in hits if not _skipped(h.split(":", 1)[0]) and not blocked(h.split(":", 1)[0])]
        if not hits:
            return f"[{name}] 결과 없음"
        more = f"\n…({SEARCH_MAX_HITS}개까지만, 더 좁혀 검색하세요)" if len(hits) > SEARCH_MAX_HITS else ""
        return f"[{name}]\n" + "\n".join(hits[:SEARCH_MAX_HITS]) + more


def repo_from_settings(s) -> CodeRepo:
    return CodeRepo(s.code_repo_dir(), s.code_branch, s.code_git_url, s.code_git_ssh_key)


_BRANCH = {"type": "string", "description": "브랜치 이름. 질문에 브랜치·버전이 없으면 비운다 (기본 브랜치)."}
TOOLS = [
    {"name": "list_branches", "description": "레포의 브랜치 목록과 기본 브랜치. 질문에 브랜치나 버전(1.4.0 등)이 나오면 먼저 확인한다.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "search_code", "description": "브랜치 전체에서 정규식(대소문자 무시)으로 줄을 찾는다. glob으로 파일을 좁힐 수 있다 (예: *.kt).",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "glob": {"type": "string"},
                                                       "branch": _BRANCH}, "required": ["query"]}},
    {"name": "read_file", "description": f"파일을 줄 번호와 함께 읽는다. 한 번에 최대 {READ_MAX_LINES}줄.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer"},
                                                       "end": {"type": "integer"}, "branch": _BRANCH},
                      "required": ["path"]}},
    {"name": "list_dir", "description": "디렉터리 목록 (레포 루트 기준 상대 경로, 비우면 루트).",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "branch": _BRANCH}}},
]

PROMPT = """너는 팀 앱 레포의 코드를 읽고 개발자 질문에 답한다. 도구로 직접 확인한 코드만 근거로 쓴다.
질문에 브랜치나 버전(예: 1.4.0, 릴리즈, develop)이 나오면 list_branches로 맞는 브랜치를 찾아 모든 도구에 branch로 넘긴다.
없으면 branch를 비운다(기본 브랜치). 브랜치끼리 비교하라는 질문이면 각 브랜치를 따로 읽는다.
먼저 search_code로 위치를 찾고, 질문에 답할 만큼만 read_file로 읽는다. 답이 나오면 더 읽지 않는다. 추측하지 않고, 못 찾으면 못 찾았다고 쓴다.

답은 질문이 묻는 것만 짧게 쓴다. 질문의 핵심 단어가 범위다.
- "조건"·"언제 보여"를 물으면 노출·분기 조건만 쓴다. 누른 뒤의 동작, ViewModel·API 처리 흐름, 실패 처리는
  질문에 "동작", "흐름", "누르면", "처리"가 있을 때만 쓴다. "어디 있어"를 물으면 위치만 쓴다.
- 형식:
  브랜치: <이름>
  **결론**: 2~3문장 평문. 기획자도 읽을 수 있게 화면·동작 말로 쓰고 변수·함수·클래스 이름은 쓰지 않는다.
            (예: "Skip은 인트로 영상이 나오는 동안과 레버 화면에서 보이고, 누르면 영상과 레버를 건너뛰고 바로 뽑기를 요청해요.
             온보딩의 첫 뽑기에는 Skip이 없어요.")
  근거 불릿 최대 4개: 각 불릿도 평문 한 줄 + 끝에 `파일명:줄`. 코드 이름은 꼭 필요할 때만 하나.
- 코드 블록은 질문이 코드를 보여 달라고 할 때만. 번호 붙은 섹션·"참고"·"함정"·추가 제안은 쓰지 않는다.
- 범위 밖이지만 알아 둘 만한 게 있으면 마지막에 "더 볼 것: 누른 뒤 동작" 처럼 이름만 한 줄로 쓴다 (질문하면 답한다).
정책(기획) 판단은 하지 않고 코드가 실제로 어떻게 동작하는지만 말한다. 말투는 해요체."""


@dataclass
class CodeAnswer:
    text: str
    files: list[tuple[str, str]] = field(default_factory=list)   # 읽은 (브랜치, 파일) — 근거
    usage: Usage | None = None                         # 여러 호출의 합
    steps: int = 0
    stopped: str | None = None                         # 상한에 닿아 멈춘 이유


def _add(total: Usage | None, u: Usage | None) -> Usage | None:
    if u is None:
        return total
    if total is None:
        return Usage(u.feature, u.model, input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                     latency_ms=u.latency_ms, cost_usd=u.cost_usd, user=u.user)
    total.input_tokens += u.input_tokens
    total.output_tokens += u.output_tokens
    total.latency_ms += u.latency_ms
    total.cost_usd = round(total.cost_usd + u.cost_usd, 6)
    return total


class CodeQA:
    def __init__(self, repo: CodeRepo, api_key: str, model: str, max_steps: int = 8, max_input_tokens: int = 80_000,
                 client=None):
        self.repo, self.model = repo, model
        self.max_steps, self.max_input_tokens = max_steps, max_input_tokens
        self.llm = LLMClient(api_key, client=client)

    def _run_tool(self, name: str, args: dict, files: list[tuple[str, str]]) -> str:
        branch = (args.get("branch") or "").strip() or None
        try:
            if name == "list_branches":
                names = self.repo.branches()
                return f"기본 브랜치: {self.repo.default_branch()}\n" + "\n".join(names[:300])
            if name == "search_code":
                return self.repo.search_code(args.get("query", ""), args.get("glob"), branch)
            if name == "read_file":
                out = self.repo.read_file(args.get("path", ""), args.get("start", 1), args.get("end"), branch)
                if out.startswith("["):  # 읽기 성공 → 근거로 남긴다 (브랜치, 경로)
                    key = (branch or self.repo.default_branch(), self.repo._clean(args.get("path", "")))
                    if key not in files:
                        files.append(key)
                return out
            if name == "list_dir":
                return self.repo.list_dir(args.get("path", ""), branch)
            return f"모르는 도구: {name}"
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            return f"오류: {e}"

    def answer(self, question: str, user: str | None = None) -> CodeAnswer:
        messages: list[dict] = [{"role": "user", "content": question}]
        files: list[tuple[str, str]] = []
        total: Usage | None = None
        used_input = 0
        stopped = None
        for step in range(1, self.max_steps + 1):
            last = step == self.max_steps or used_input >= self.max_input_tokens
            if last and step != self.max_steps:
                stopped = f"입력 토큰 상한({self.max_input_tokens:,})"
            elif last:
                stopped = f"반복 상한({self.max_steps}회)"
            kwargs = {"tools": TOOLS, "tool_choice": {"type": "none"}} if last else {"tools": TOOLS}
            msg = self.llm.create("code_qa", model=self.model, user=user, max_tokens=ANSWER_MAX_TOKENS, system=PROMPT,
                                  messages=messages, **kwargs)
            u = getattr(msg, "usage_record", None)
            total = _add(total, u)
            used_input += u.input_tokens if u else 0
            calls = [b for b in msg.content if getattr(b, "type", "") == "tool_use"]
            if last or not calls:
                text = text_of(msg).strip() or "코드에서 답을 찾지 못했어요."
                return CodeAnswer(text, files, total, step, stopped if calls or last else None)
            messages.append({"role": "assistant", "content": msg.content})
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": b.id, "content": self._run_tool(b.name, b.input or {}, files)}
                for b in calls]})
        return CodeAnswer("코드에서 답을 찾지 못했어요.", files, total, self.max_steps, stopped)
