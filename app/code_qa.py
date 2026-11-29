"""개발자용 코드 질문 (EXPERIMENTS 7) — 서버에 clone해 둔 앱 레포를 읽기 전용 도구로 보고 답한다.

- LLM이 GitHub API를 직접 부르지 않는다. 서버의 clone(CODE_REPO_PATH)만 읽고, 갱신은 git pull(처리기)로.
- 도구 3개: list_dir · read_file · search_code. 경로는 clone 안으로만, 비밀이 들어 있을 수 있는 파일은 막는다
  (local.properties·keystore·google-services.json·.env 등).
- 도구 호출 루프가 생기는 유일한 곳 → 반복 횟수(CODE_MAX_STEPS)와 누적 입력 토큰(CODE_MAX_INPUT_TOKENS) 상한,
  상한에 닿으면 도구 없이 지금까지 본 것으로 답하게 한다. LLM 호출은 전부 LLMClient(사용량·예산)를 거친다.
- 누가·어디서 쓸 수 있는지(개발자 역할·개발 채널)는 API가 확인한다 (app/api/routers/policies.py).
"""
from __future__ import annotations

import fnmatch
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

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
READ_MAX_LINES = 200
SEARCH_MAX_HITS = 40


def blocked(path: Path) -> bool:
    return any(fnmatch.fnmatch(path.name.lower(), pat.lower()) for pat in BLOCKED)


class CodeRepo:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def _resolve(self, rel: str) -> Path:
        p = (self.root / (rel or ".").lstrip("/")).resolve()
        if p != self.root and self.root not in p.parents:
            raise ValueError("레포 밖 경로는 볼 수 없어요")
        if any(part in SKIP_DIRS for part in p.relative_to(self.root).parts) or blocked(p):
            raise ValueError("볼 수 없는 경로예요 (빌드 산출물이거나 비밀이 있을 수 있는 파일)")
        return p

    def _files(self):
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                p = Path(dirpath) / name
                if p.suffix in TEXT_EXT and not blocked(p) and p.stat().st_size <= MAX_FILE_BYTES:
                    yield p

    def list_dir(self, path: str = ".") -> str:
        p = self._resolve(path)
        if not p.is_dir():
            return f"디렉터리가 아님: {path}"
        items = sorted(c for c in p.iterdir() if c.name not in SKIP_DIRS and not blocked(c))
        lines = [f"{c.name}/" if c.is_dir() else c.name for c in items[:200]]
        return "\n".join(lines) + ("\n…(200개까지만)" if len(items) > 200 else "")

    def read_file(self, path: str, start: int = 1, end: int | None = None) -> str:
        p = self._resolve(path)
        if not p.is_file():
            return f"파일이 아님: {path}"
        if p.suffix not in TEXT_EXT or p.stat().st_size > MAX_FILE_BYTES:
            return "텍스트 소스 파일만 읽을 수 있어요"
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(start or 1))
        end = min(len(lines), int(end) if end else start + READ_MAX_LINES - 1, start + READ_MAX_LINES - 1)
        body = "\n".join(f"{i:5} {lines[i - 1]}" for i in range(start, end + 1))
        more = f"\n…(총 {len(lines)}줄, 이어서 보려면 start={end + 1})" if end < len(lines) else ""
        return f"{p.relative_to(self.root)} ({start}-{end}/{len(lines)})\n{body}{more}"

    def search_code(self, query: str, glob: str | None = None) -> str:
        try:
            rx = re.compile(query, re.IGNORECASE)
        except re.error:
            rx = re.compile(re.escape(query), re.IGNORECASE)
        hits = []
        for p in self._files():
            rel = str(p.relative_to(self.root))
            if glob and not fnmatch.fnmatch(rel, glob) and not fnmatch.fnmatch(p.name, glob):
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{rel}:{n}: {line.strip()[:160]}")
                    if len(hits) >= SEARCH_MAX_HITS:
                        return "\n".join(hits) + f"\n…({SEARCH_MAX_HITS}개까지만, 더 좁혀 검색하세요)"
        return "\n".join(hits) or "결과 없음"

    def pull(self) -> str:
        """git pull --ff-only (처리기가 주기적으로). 읽기 전용 deploy key는 서버 설정 몫."""
        r = subprocess.run(["git", "-C", str(self.root), "pull", "--ff-only", "--quiet"],
                           capture_output=True, text=True, timeout=120)
        return (r.stdout + r.stderr).strip() or "ok"


TOOLS = [
    {"name": "search_code", "description": "레포 전체에서 정규식(대소문자 무시)으로 줄을 찾는다. glob으로 파일을 좁힐 수 있다 (예: *.kt).",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "glob": {"type": "string"}},
                      "required": ["query"]}},
    {"name": "read_file", "description": f"파일을 줄 번호와 함께 읽는다. 한 번에 최대 {READ_MAX_LINES}줄.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer"},
                                                       "end": {"type": "integer"}}, "required": ["path"]}},
    {"name": "list_dir", "description": "디렉터리 목록 (레포 루트 기준 상대 경로).",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
]

PROMPT = """너는 팀 앱 레포의 코드를 읽고 개발자 질문에 답한다. 도구(search_code, read_file, list_dir)로 직접 확인한 코드만 근거로 쓴다.
먼저 search_code로 위치를 찾고, 필요한 부분만 read_file로 읽는다. 추측으로 답하지 않는다. 못 찾으면 못 찾았다고 쓴다.
답은 한국어로 짧게: 결론 → 근거 위치(`경로:줄`) → 필요하면 핵심 코드 몇 줄. 정책(기획) 판단은 하지 않고 코드가 실제로 어떻게 동작하는지만 말한다."""


@dataclass
class CodeAnswer:
    text: str
    files: list[str] = field(default_factory=list)   # 읽은 파일 (근거)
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

    def _run_tool(self, name: str, args: dict, files: list[str]) -> str:
        try:
            if name == "search_code":
                return self.repo.search_code(args.get("query", ""), args.get("glob"))
            if name == "read_file":
                out = self.repo.read_file(args.get("path", ""), args.get("start", 1), args.get("end"))
                if not out.startswith(("파일이 아님", "텍스트 소스")) and args.get("path") not in files:
                    files.append(args.get("path"))
                return out
            if name == "list_dir":
                return self.repo.list_dir(args.get("path", "."))
            return f"모르는 도구: {name}"
        except (ValueError, OSError) as e:
            return f"오류: {e}"

    def answer(self, question: str, user: str | None = None) -> CodeAnswer:
        messages: list[dict] = [{"role": "user", "content": question}]
        files: list[str] = []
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
            msg = self.llm.create("code_qa", model=self.model, user=user, max_tokens=1500, system=PROMPT,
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
