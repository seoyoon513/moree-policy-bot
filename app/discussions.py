"""정리되지 않은 디스코드 논의 — 정책 문서에서 못 찾았을 때 보는 마지막 출처 (EXPERIMENTS 6).

디스코드 봇 API에는 메시지 검색이 없다 → 봇이 지정 채널(DISCUSSION_CHANNEL_IDS)의 메시지를 받는 대로
API로 보내고, API가 로컬에 쌓아 스레드 단위로 따로 인덱싱한다.

- 저장: data/discussions/messages.jsonl (추가만 하는 줄. 같은 message_id는 마지막 줄이 이긴다 → 수정·삭제도 줄 추가)
  팀 대화 원문이라 data/(gitignore)에만 둔다.
- 파일 정리: 하루 한 번 파일을 현재 상태로 다시 쓴다. 추가만 하는 방식이라 디스코드에서 지운 메시지의 원문·수정 전
  내용이 파일에 남기 때문 (검색에선 빠지지만 서버 파일엔 보임). 보관 기간(DISCUSSION_RETENTION_DAYS)이 지난 메시지도 이때 지운다.
- 인덱스: 정책 컬렉션과 섞지 않는 별도 컬렉션(<컬렉션>_discussions). 스레드 하나 = 문서 하나(길면 청크로 나뉨).
  섞으면 정리·승인된 결정과 잡담이 같은 검색 결과에 올라와 "근거 기반" 답변이 흐려진다.
- 인덱싱은 백그라운드 처리기가 파일이 바뀌었을 때만 (내용 해시 비교라 안 바뀐 스레드는 임베딩 비용 0).
- 답변에서는 "미정리 논의"로 표시하고 결정처럼 단정하지 않는다.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.jsonl import split_lines
from app.rag.models import PolicyDocument
from shared.config import Settings
from shared.domain import KST

log = logging.getLogger("policy-api")

PREFIX = "dc-"
DOC_TYPE = "디스코드"
_lock = threading.Lock()


def collection_name(s: Settings) -> str:
    return f"{s.chroma_collection}_discussions"


def _created(m: dict) -> datetime | None:
    try:
        dt = datetime.fromisoformat(m["created_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class DiscussionLog:
    def __init__(self, data_dir: str | Path, retention_days: int = 0):
        self.path = Path(data_dir) / "discussions" / "messages.jsonl"
        self.retention_days = retention_days

    def _expired(self, m: dict, now: datetime | None = None) -> bool:
        """보관 기간이 지났나. 작성일을 모르면 지우지 않는다."""
        if self.retention_days <= 0:
            return False
        created = _created(m)
        now = now or datetime.now(timezone.utc)
        return created is not None and created < now - timedelta(days=self.retention_days)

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
                   if not self._expired(m)  # 보관 기간 지난 메시지는 봇이 채우기로 다시 보내도 받지 않는다
                   and any(current.get(m["message_id"], {}).get(k) != m.get(k) for k in ("content", "thread_name"))]
        return self.append(changed)

    def delete(self, message_id: str) -> int:
        return self.append([{"message_id": message_id, "deleted": True}])

    def messages(self, now: datetime | None = None) -> list[dict]:
        """현재 메시지들 (삭제·보관 기간 지난 것 제외). 깨진 줄은 건너뛴다."""
        if not self.path.exists():
            return []
        return [m for m in self._latest(self.path.read_text(encoding="utf-8")) if not self._expired(m, now)]

    @staticmethod
    def _latest(text: str) -> list[dict]:
        latest: dict[str, dict] = {}
        for raw in split_lines(text):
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

    def compact(self, now: datetime | None = None) -> tuple[int, int] | None:
        """파일을 현재 메시지만으로 다시 쓴다 → 지운 메시지 원문·수정 전 내용·보관 기간 지난 메시지가 파일에서 없어진다.
        바뀔 게 없으면 파일을 건드리지 않는다 (수정 시각이 바뀌면 재인덱싱이 돈다). (전 줄 수, 후 줄 수) 또는 None."""
        with _lock:
            if not self.path.exists():
                return None
            old = self.path.read_text(encoding="utf-8")
            keep = [m for m in self._latest(old) if not self._expired(m, now)]
            new = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in keep)
            if new == old:
                return None
            tmp = self.path.with_suffix(".jsonl.tmp")
            tmp.write_text(new, encoding="utf-8")
            os.replace(tmp, self.path)  # 중간에 죽어도 옛 파일이나 새 파일 둘 중 하나만 남는다
        return len(split_lines(old)), len(keep)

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
        self.log = DiscussionLog(settings.data_dir, settings.discussion_retention_days)
        self.indexed_mtime = 0.0
        self.compacted_on = None  # 파일 정리를 마지막으로 한 날짜 (KST)

    def compact_if_due(self, now: datetime | None = None):
        """하루 한 번 파일 정리 (API 시작 직후 첫 바퀴에도 한 번)."""
        today = (now or datetime.now(timezone.utc)).astimezone(KST).date()
        if self.compacted_on == today:
            return None
        self.compacted_on = today
        result = self.log.compact(now)
        if result:
            log.info("디스코드 논의 파일 정리: %d줄 → %d줄 (보관 %s)", *result,
                     f"{self.log.retention_days}일" if self.log.retention_days > 0 else "무기한")
        return result

    def sync_if_changed(self, now: datetime | None = None):
        self.compact_if_due(now)  # 지운 메시지가 빠지면 파일이 바뀌어 아래에서 재인덱싱된다
        mtime = self.log.mtime()
        if not mtime or mtime == self.indexed_mtime:
            return None
        from app.rag.ingest import ingest_documents
        docs = thread_documents(self.log.messages(now))
        # 스레드가 지워지는 일은 드물고(메시지 삭제로 빈 스레드) 이 컬렉션은 원본 파일에서 언제든 다시 만들 수 있다
        result = ingest_documents(docs, self.embedder, self.store, self.s, allow_mass_delete=True)
        self.indexed_mtime = mtime
        log.info("디스코드 논의 인덱싱 (스레드 %d, 갱신 %d, 건너뜀 %d)", len(docs), result.updated_pages,
                 result.skipped_pages)
        return result
