"""정리 안 된 디스코드 논의(6) 테스트. 디스코드·임베딩·Claude 호출 없음, 대화 내용은 가짜."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import discord
from fastapi.testclient import TestClient

from app.api import deps
from app.api.main import app
from app.discussions import DiscussionIndexer, DiscussionLog, thread_documents
from app.rag.generator import build_context
from app.rag.retriever import Retriever
from app.rag.store import VectorStore
from bot import discussions as bot_disc
from bot import mention
from shared.config import Settings
from test_rag_api import FakeEmbedder, FakeGenerator


def _m(mid, content, thread="t1", at="2026-11-20T10:00:00+00:00", **kw):
    return {"message_id": mid, "thread_id": thread, "thread_name": "스킵 버튼 논의", "channel_name": "dev",
            "author": kw.get("author", "A"), "content": content, "created_at": at,
            "jump_url": f"https://discord.com/channels/1/2/{mid}"}


# --- 저장 (app/discussions.py) ---
def test_log_dedupes_resends_and_applies_edits_and_deletes(tmp_path):
    log = DiscussionLog(tmp_path)
    assert log.upsert([_m("1", "스킵은 3초 뒤?"), _m("2", "좋아요")]) == 2
    assert log.upsert([_m("1", "스킵은 3초 뒤?")]) == 0          # 봇 재시작 채우기로 다시 와도 줄이 늘지 않는다
    assert log.upsert([_m("1", "스킵은 5초 뒤?")]) == 1          # 수정
    log.delete("2")
    assert [(m["message_id"], m["content"]) for m in log.messages()] == [("1", "스킵은 5초 뒤?")]
    log.path.write_text(log.path.read_text() + "{깨진 줄\n")
    assert len(log.messages()) == 1


def test_thread_documents_group_by_thread_in_time_order():
    docs = thread_documents([_m("2", "그럼 3초로", at="2026-11-20T10:05:00+00:00", author="B"),
                             _m("1", "스킵 언제 보여줘요?"), _m("3", "다른 채널 얘기", thread="t2"),
                             _m("4", "   ")])
    d = next(d for d in docs if d.page_id == "dc-t1")
    assert d.body.splitlines() == ["[11-20 19:00] A: 스킵 언제 보여줘요?", "[11-20 19:05] B: 그럼 3초로"]
    assert d.url.endswith("/1") and d.metadata["doc_type"] == "디스코드"
    assert d.metadata["last_message_at"] == "2026-11-20 10:05"
    assert {d.page_id for d in docs} == {"dc-t1", "dc-t2"}


def test_indexer_runs_only_when_file_changed(tmp_path):
    s = Settings(_env_file=None, data_dir=str(tmp_path))
    store = VectorStore(None, f"test_{uuid.uuid4().hex[:8]}")
    idx = DiscussionIndexer(s, FakeEmbedder(), store)
    assert idx.sync_if_changed() is None                      # 아직 메시지 없음
    idx.log.upsert([_m("1", "스킵 버튼은 3초 뒤에 노출하기로")])
    assert idx.sync_if_changed().updated_pages == 1
    assert idx.sync_if_changed() is None                      # 파일 그대로 → 다시 안 돈다
    hits = Retriever(FakeEmbedder(), store).search("스킵 버튼 노출")
    assert hits and hits[0].metadata["doc_type"] == "디스코드" and "[디스코드 논의]" in hits[0].text


# --- API ---
def test_collect_api_is_off_unless_enabled(tmp_path):
    app.dependency_overrides[deps.get_settings] = lambda: Settings(_env_file=None, data_dir=str(tmp_path))
    try:
        assert TestClient(app).post("/discussions/messages", json={"messages": [_m("1", "x")]}).status_code == 503
        app.dependency_overrides[deps.get_settings] = lambda: Settings(_env_file=None, data_dir=str(tmp_path),
                                                                       discussion_enabled=True)
        c = TestClient(app)
        r = c.post("/discussions/messages", json={"messages": [_m("1", "x"), _m("2", "y")]})
        assert r.status_code == 202 and r.json() == {"received": 2, "written": 2}
        assert c.delete("/discussions/messages/1").status_code == 202
        assert [m["message_id"] for m in DiscussionLog(tmp_path).messages()] == ["2"]
    finally:
        app.dependency_overrides.clear()


class _NoHits:
    def search(self, *a, **kw):
        return []


def test_answers_fall_back_to_discussions_only_when_policy_has_nothing():
    store = VectorStore(None, f"test_{uuid.uuid4().hex[:8]}")
    emb = FakeEmbedder()
    from app.rag.ingest import ingest_documents
    ingest_documents(thread_documents([_m("1", "스킵 버튼은 3초 뒤에 노출하기로 해요")]), emb, store,
                     Settings(_env_file=None))
    app.dependency_overrides[deps.get_settings] = lambda: Settings(_env_file=None, rag_min_score=0.0)
    app.dependency_overrides[deps.get_retriever] = lambda: _NoHits()
    app.dependency_overrides[deps.get_discussion_retriever] = lambda: Retriever(emb, store)
    app.dependency_overrides[deps.get_generator] = lambda: FakeGenerator()
    try:
        body = TestClient(app).post("/policies/answers", json={"question": "스킵 버튼 언제 나와?"}).json()
        assert body["fallback"] == "discussion" and body["sources"][0]["page_id"] == "dc-t1"
        app.dependency_overrides[deps.get_discussion_retriever] = lambda: None   # 꺼져 있으면 지금처럼
        body = TestClient(app).post("/policies/answers", json={"question": "스킵 버튼 언제 나와?"}).json()
        assert body["fallback"] is None and body["sources"] == [] and body["answer"] == "없음"
    finally:
        app.dependency_overrides.clear()


def test_answer_context_marks_unsummarized_discussion():
    from app.rag.models import SearchHit
    ctx = build_context([SearchHit("dc-1", "스킵 버튼 논의", "u", "A: 3초", 0.9, {"doc_type": "디스코드"})])
    assert 'kind="미정리 논의"' in ctx


# --- 봇 (bot/discussions.py) ---
def _discord_msg(channel, *, bot=False):
    return NS(id=42, content="스킵은 3초 뒤", attachments=[NS(filename="a.png")], guild=NS(id=1),
              author=NS(bot=bot, display_name="사용자A", name="a"), channel=channel,
              created_at=datetime(2026, 11, 20, 10, tzinfo=timezone.utc), jump_url="https://discord.com/channels/1/9/42")


def _thread(parent_id=100):
    t = MagicMock(spec=discord.Thread)
    t.id, t.name, t.parent = 9, "스킵 버튼 논의", NS(id=parent_id, name="dev")
    return t


def test_bot_watches_threads_by_parent_channel_and_skips_bots():
    assert bot_disc.is_watched(_discord_msg(_thread()), {100})
    assert not bot_disc.is_watched(_discord_msg(_thread(parent_id=200)), {100})
    assert bot_disc.is_watched(_discord_msg(NS(id=100, name="dev")), {100})           # 일반 채널 메시지
    assert not bot_disc.is_watched(_discord_msg(_thread(), bot=True), {100})
    assert not bot_disc.is_watched(_discord_msg(_thread()), set())                     # 설정 없으면 꺼짐


def test_bot_payload_for_thread_and_channel():
    p = bot_disc.to_payload(_discord_msg(_thread()))
    assert (p["thread_id"], p["thread_name"], p["channel_name"]) == ("9", "스킵 버튼 논의", "dev")
    assert p["content"] == "스킵은 3초 뒤 [첨부: a.png]" and p["created_at"].startswith("2026-11-20T10:00")
    p = bot_disc.to_payload(_discord_msg(NS(id=100, name="dev")))
    assert (p["thread_id"], p["thread_name"]) == ("100", "#dev")


def test_bot_send_batches_and_stops_on_failure(monkeypatch):
    calls = []

    async def fake_api(method, path, **kw):
        calls.append(len(kw["json"]["messages"]))
        return (202, {}) if len(calls) == 1 else (503, {"detail": "꺼짐"})
    monkeypatch.setattr(bot_disc, "call_api", fake_api)
    assert asyncio.run(bot_disc.send([{"message_id": str(i)} for i in range(250)])) == 100
    assert calls == [100, 100]


def test_mention_marks_discussion_fallback(monkeypatch):
    sent = []

    async def fake_api(method, path, **kw):
        return 200, {"answer": "디스코드에서 3초로 논의됨 [1]", "sources": [], "usage": None, "fallback": "discussion"}

    async def fake_send(message, text):
        sent.append(text)
    monkeypatch.setattr(mention, "call_api", fake_api)
    monkeypatch.setattr(mention, "send_chunked", fake_send)

    class Ch:
        def typing(self):
            class T:
                async def __aenter__(self): return None
                async def __aexit__(self, *a): return False
            return T()
    msg = NS(content="<@999> 스킵 언제 나와?", author=NS(id=1, bot=False), guild=None, reference=None,
             mentions=[], role_mentions=[], channel=Ch(), id=1)

    async def collect(*a):
        return None
    monkeypatch.setattr(mention, "collect_context", collect)
    asyncio.run(mention.handle_mention(msg, NS(id=999)))
    assert mention.DISCUSSION_NOTE in sent[0] and "디스코드에서 3초로" in sent[0]


def test_weak_policy_hits_rule():
    from app.api.routers.policies import weak_policy_hits
    from app.rag.models import SearchHit

    def hit(score=None):
        return SearchHit("p", "t", "u", "x", 0.5, {} if score is None else {"rerank": score})
    assert weak_policy_hits([], 3)
    assert weak_policy_hits([hit(2), hit(2)], 3)          # 리랭크했는데 직접 답하는 문서가 없음
    assert not weak_policy_hits([hit(3), hit(2)], 3)
    assert not weak_policy_hits([hit(), hit()], 3)        # 리랭크 안 함 → 결과가 있으면 약하다고 보지 않는다


class _Hits:
    def __init__(self, hits):
        self.hits = hits

    def search(self, *a, **kw):
        return list(self.hits)


def test_weak_policy_answer_adds_discussions_as_extra():
    from app.rag.models import SearchHit
    policy = SearchHit("p9", "비슷한 화면 X 버튼", "u", "x", 0.6, {"rerank": 2, "status": "최종결정"})
    disc = SearchHit("dc-t1", "스킵 버튼 논의", "u2", "skip 왼쪽 X 오른쪽", 0.7, {"doc_type": "디스코드"})
    app.dependency_overrides[deps.get_settings] = lambda: Settings(_env_file=None)
    app.dependency_overrides[deps.get_retriever] = lambda: _Hits([policy])
    app.dependency_overrides[deps.get_discussion_retriever] = lambda: _Hits([disc])
    app.dependency_overrides[deps.get_generator] = lambda: FakeGenerator()
    try:
        body = TestClient(app).post("/policies/answers", json={"question": "X 버튼 어디 둬?"}).json()
        assert body["fallback"] == "discussion_extra" and [s["page_id"] for s in body["sources"]] == ["p9", "dc-t1"]
        app.dependency_overrides[deps.get_retriever] = lambda: _Hits([SearchHit("p1", "a", "u", "x", 0.9, {"rerank": 3})])
        body = TestClient(app).post("/policies/answers", json={"question": "X 버튼 어디 둬?"}).json()
        assert body["fallback"] is None and [s["page_id"] for s in body["sources"]] == ["p1"]
    finally:
        app.dependency_overrides.clear()


# --- 파일 정리·보관 기간 ---
NOW = datetime(2026, 11, 30, 3, tzinfo=timezone.utc)


def test_compact_removes_deleted_originals_and_old_edits(tmp_path):
    log = DiscussionLog(tmp_path)
    log.upsert([_m("1", "스킵은 3초 뒤?"), _m("2", "실수로 올린 내용")])
    log.upsert([_m("1", "스킵은 5초 뒤?")])
    log.delete("2")
    assert "실수로 올린 내용" in log.path.read_text()             # 추가만 하는 파일이라 원문이 남아 있다
    assert log.compact(NOW) == (4, 1)
    text = log.path.read_text()
    assert "실수로 올린 내용" not in text and "3초" not in text and "5초" in text
    assert [m["message_id"] for m in log.messages()] == ["1"]
    mtime = log.mtime()
    assert log.compact(NOW) is None and log.mtime() == mtime      # 바뀔 게 없으면 파일을 건드리지 않는다 (재인덱싱 안 돔)


def test_retention_drops_old_messages_and_refuses_resends(tmp_path):
    log = DiscussionLog(tmp_path)                                 # 무기한으로 쌓아 둔 파일
    log.upsert([_m("old", "8월 논의", at="2026-08-01T00:00:00+00:00"), _m("new", "11월 논의")])
    kept = DiscussionLog(tmp_path, retention_days=90)
    assert [m["message_id"] for m in kept.messages(NOW)] == ["new"]
    assert kept.compact(NOW) == (2, 1) and "8월 논의" not in kept.path.read_text()
    assert kept.upsert([_m("old", "8월 논의", at="2026-08-01T00:00:00+00:00")]) == 0   # 봇 채우기로 다시 와도 안 받음
    assert len(DiscussionLog(tmp_path).messages()) == 1           # 0 = 무기한이면 작성일로 거르지 않는다


def test_indexer_compacts_once_a_day_and_drops_expired_threads(tmp_path):
    s = Settings(_env_file=None, data_dir=str(tmp_path), discussion_retention_days=30)
    store = VectorStore(None, f"test_{uuid.uuid4().hex[:8]}")
    idx = DiscussionIndexer(s, FakeEmbedder(), store)
    idx.log.upsert([_m("1", "스킵 버튼은 3초 뒤에", thread="t1", at="2026-11-20T10:00:00+00:00"),
                    _m("2", "온보딩 레버는 길게", thread="t2", at="2026-11-25T10:00:00+00:00")])
    assert idx.sync_if_changed(NOW).updated_pages == 2
    calls = []
    idx.log.compact = lambda now=None: calls.append(now)
    idx.sync_if_changed(NOW)
    assert calls == []                                            # 같은 날엔 다시 정리하지 않는다
    del idx.log.compact
    later = NOW + timedelta(days=21)                              # 12-21: t1(11-20)만 30일을 넘김
    idx.sync_if_changed(later)
    assert {h.page_id for h in Retriever(FakeEmbedder(), store).search("스킵 레버", k=5)} == {"dc-t2"}
