"""정리되지 않은 디스코드 논의 — 정책 문서에서 못 찾았을 때 보는 마지막 출처 (EXPERIMENTS 6).

디스코드 봇 API에는 메시지 검색이 없다 → 봇이 지정 채널(DISCUSSION_CHANNEL_IDS)의 메시지를 받는 대로
API로 보내고, API가 로컬에 쌓아 스레드 단위로 따로 인덱싱한다.

- 저장: data/discussions/messages.jsonl (추가만 하는 줄. 같은 message_id는 마지막 줄이 이긴다 → 수정·삭제도 줄 추가)
  팀 대화 원문이라 data/(gitignore)에만 둔다.
- 인덱스: 정책 컬렉션과 섞지 않는 별도 컬렉션(<컬렉션>_discussions). 스레드 하나 = 문서 하나(길면 청크로 나뉨).
  섞으면 정리·승인된 결정과 잡담이 같은 검색 결과에 올라와 "근거 기반" 답변이 흐려진다.
- 인덱싱은 백그라운드 처리기가 파일이 바뀌었을 때만 (내용 해시 비교라 안 바뀐 스레드는 임베딩 비용 0).
- 답변에서는 "미정리 논의"로 표시하고 결정처럼 단정하지 않는다.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from pathlib import Path

from app.rag.models import PolicyDocument
from shared.config import Settings
from shared.domain import KST

log = logging.getLogger("policy-api")

PREFIX = "dc-"
DOC_TYPE = "디스코드"
_lock = threading.Lock()


def collection_name(s: Settings) -> str:
    return f"{s.chroma_collection}_discussions"


class DiscussionLog:
    def __init__(self, data_dir: str | Path):
        self.path = Path(data_dir) / "discussions" / "messages.jsonl"

    def append(self, lines: list[dict]) -> int:
        if not lines:
            return 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _lock, self.path.open("a", encoding="utf-8") as f:
            for line in lines:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
        return len(lines)

    def upsert(self, messages: list[dict]) -> int:
        """새 메시지·수정된 메시지만 줄을 추가한다 (봇이 재시작마다 지난 메시지를 다시 보내도 파일이 늘지 않게)."""
        current = {m["message_id"]: m for m in self.messages()}
        changed = [m | {"deleted": False} for m in messages
                   if any(current.get(m["message_id"], {}).get(k) != m.get(k) for k in ("content", "thread_name"))]
        return self.append(changed)

    def delete(self, message_id: str) -> int:
        return self.append([{"message_id": message_id, "deleted": True}])

    def messages(self) -> list[dict]:
        """현재 메시지들 (삭제 제외). 깨진 줄은 건너뛴다."""
        latest: dict[str, dict] = {}
        if not self.path.exists():
            return []
        for raw in self.path.read_text(encoding="utf-8").splitlines():
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            mid = m.get("message_id")
            if not mid:
                continue
            if m.get("deleted"):
                latest.pop(mid, None)
            else:
                latest[mid] = latest.get(mid, {}) | m
        return list(latest.values())

    def mtime(self) -> float:
        return self.path.stat().st_mtime if self.path.exists() else 0.0


def _line(m: dict) -> str:
    try:
        ts = datetime.fromisoformat(m["created_at"]).astimezone(KST).strftime("%m-%d %H:%M")
    except (KeyError, ValueError):
        ts = ""
    return f"[{ts}] {m.get('author', '')}: {m.get('content', '').strip()}"


def thread_documents(messages: list[dict]) -> list[PolicyDocument]:
    """메시지 → 스레드별 검색 문서. 본문은 시간순 '[MM-DD HH:MM] 이름: 내용' 줄."""
    threads: dict[str, list[dict]] = {}
    for m in messages:
        if (m.get("content") or "").strip():
            threads.setdefault(str(m.get("thread_id")), []).append(m)
    docs = []
    for tid, ms in threads.items():
        ms.sort(key=lambda m: m.get("created_at", ""))
        first, last = ms[0], ms[-1]
        docs.append(PolicyDocument(
            page_id=f"{PREFIX}{tid}",
            title=first.get("thread_name") or f"#{first.get('channel_name', '')}",
            url=first.get("jump_url", ""),
            body="\n".join(_line(m) for m in ms),
            metadata={"doc_type": DOC_TYPE, "channel": first.get("channel_name", ""),
                      "last_message_at": last.get("created_at", "")[:16].replace("T", " "),
                      "last_edited": last.get("created_at", "")},
        ))
    return docs


class DiscussionIndexer:
    """파일이 바뀌었을 때만 다시 인덱싱 (처리기가 30초마다 부른다)."""

    def __init__(self, settings: Settings, embedder, store):
        self.s, self.embedder, self.store = settings, embedder, store
        self.log = DiscussionLog(settings.data_dir)
        self.indexed_mtime = 0.0

    def sync_if_changed(self):
        mtime = self.log.mtime()
        if not mtime or mtime == self.indexed_mtime:
            return None
        from app.rag.ingest import ingest_documents
        docs = thread_documents(self.log.messages())
        # 스레드가 지워지는 일은 드물고(메시지 삭제로 빈 스레드) 이 컬렉션은 원본 파일에서 언제든 다시 만들 수 있다
        result = ingest_documents(docs, self.embedder, self.store, self.s, allow_mass_delete=True)
        self.indexed_mtime = mtime
        log.info("디스코드 논의 인덱싱 (스레드 %d, 갱신 %d, 건너뜀 %d)", len(docs), result.updated_pages,
                 result.skipped_pages)
        return result
