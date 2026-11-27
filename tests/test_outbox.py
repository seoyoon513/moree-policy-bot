"""후속 작업 장부(A-5): 원장 줄의 ops + outbox.jsonl 결과 → 실패가 남고, 다시 실행하면 이어진다. 네트워크 없음."""
import asyncio
from datetime import timedelta

import pytest

from app import ops as ops_mod
from shared.config import Settings
from app.outbox import MAX_ATTEMPTS, NOTION_UPSERT, SPEC_REFLECT, Outbox, op_key
from app.services import followups, spec_reflect, storage


class Repo:
    def __init__(self, fail_times: int = 0):
        self.fail_times, self.calls = fail_times, []

    async def _go(self, kind, record):
        self.calls.append((kind, record["id"], record.get("version")))
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("APIResponseError: 503 service_unavailable")
        return f"https://notion.so/{record['id']}"

    async def add(self, record):
        return await self._go("add", record)

    async def update(self, record, previous):
        return await self._go("update", record)

    async def find_url(self, record_id):
        return None


def _decision(**kw):
    d = {"area": "리뷰", "topic": "리뷰 사진", "status": "최종결정", "decision": "최대 5장", "rationale": None,
         "decided_by": None, "scope": None, "external_refs": [], "open_questions": [], "source_messages": [],
         "relation": "new"}
    return d | kw


SRC = {"thread_id": "t1", "thread_name": "t", "thread_url": "u", "messages_by_index": {}}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(spec_reflect, "NOTION_SPEC_PAGES", {"리뷰": "0" * 32})
    monkeypatch.setattr(spec_reflect, "NOTION_SPEC_INBOX_PAGE", "")
    return tmp_path


def _save(repo, **kw):
    return asyncio.run(storage.save_decisions([_decision(**kw)], source=SRC, approved_by="승인자", repo=repo,
                                              plan_reflect=True))


def test_ops_are_written_into_the_ledger_line(data):
    [r] = _save(Repo())
    assert r.record["ops"] == [NOTION_UPSERT, SPEC_REFLECT]
    assert storage.current_records("t1")[0]["ops"] == [NOTION_UPSERT, SPEC_REFLECT]
    [r2] = _save(Repo(), status="논의중")
    assert r2.record["ops"] == [NOTION_UPSERT]  # 반영 대상 상태가 아니면 정책서 작업은 없다
    [r3] = asyncio.run(storage.save_decisions([_decision()], source=SRC, approved_by="a", repo=None))
    assert "ops" not in r3.record  # 노션 미설정이면 할 일 없음


def test_notion_failure_is_recorded_and_retried(data, monkeypatch):
    repo = Repo(fail_times=1)
    [r] = _save(repo)
    assert r.notion_pending and r.notion_url is None and "503" in r.notion_error
    outbox = Outbox(data)
    [p_notion, p_reflect] = outbox.pending()
    assert (p_notion.op, p_notion.attempt, p_reflect.op) == (NOTION_UPSERT, 1, SPEC_REFLECT)
    assert not p_notion.due()  # 다음 시도 시각(백오프) 전

    async def fake_reflect(saved, user=None):
        return [spec_reflect.Outcome(rec["id"], rec["topic"], "same") for rec, _ in saved]

    monkeypatch.setattr(spec_reflect, "reflect_records", fake_reflect)
    out = asyncio.run(followups.run_pending(outbox, repo, only_due=False))
    assert out["notion_done"] == 1 and out["remaining"] == 0
    assert outbox.notion_url(r.record) == f"https://notion.so/{r.record['id']}"
    assert [c[0] for c in repo.calls] == ["add", "add"]  # 첫 시도 실패 + 재시도


def test_only_current_version_is_pending(data):
    [v1] = _save(Repo(fail_times=1), status="논의중")   # v1 노션 실패
    asyncio.run(storage.save_decisions([_decision(status="논의중", relation="update", prior_id=v1.record["id"],
                                                  decision="최대 10장")], source=SRC, approved_by="a", repo=Repo()))
    # v2가 저장됐으니 v1의 노션 작업은 대기 목록에 없다 (v2 저장이 그 내용을 덮는다)
    assert Outbox(data).pending() == []


def test_gives_up_after_max_attempts_or_non_retryable(data):
    outbox = Outbox(data)
    for _ in range(MAX_ATTEMPTS):
        last = outbox.fail("aaa:1:notion_upsert", "503")
    assert last["result"] == "dead"
    assert outbox.fail("bbb:1:notion_upsert", "400 validation_error", retryable=False)["result"] == "dead"


def test_dead_and_old_pending_show_in_health(data):
    [r] = _save(Repo(fail_times=1), status="논의중")
    outbox = Outbox(data)
    outbox.fail(op_key(r.record, NOTION_UPSERT), "401 unauthorized", retryable=False)
    s = Settings(data_dir=str(data), embedding_backend="local", anthropic_api_key="k")
    ops_mod.record_sync_result(s, ok=True, result={})
    report = ops_mod.health_report(s, 1)
    assert report["status"] == "degraded" and report["followups"]["dead"] == 1
    assert any("포기한 후속 작업" in p for p in report["problems"])


def test_backoff_grows_and_caps():
    from app.outbox import BACKOFF_MAX_S, backoff
    assert backoff(1) == timedelta(minutes=1) and backoff(3) == timedelta(minutes=4)
    assert backoff(20) == timedelta(seconds=BACKOFF_MAX_S)


def test_broken_outbox_line_means_not_done_yet(data):
    outbox = Outbox(data)
    outbox.done("x:1:notion_upsert", notion_url="u")
    with outbox.path.open("a", encoding="utf-8") as f:
        f.write('{"op": "y:1:notion_up')
    assert set(outbox.latest()) == {"x:1:notion_upsert"}


def test_decision_cannot_overwrite_reserved_fields(data):
    """A-6부터 결정은 HTTP로 들어온다 → id·version·ops 같은 저장 단계 값을 덮어쓰지 못한다."""
    [r] = _save(Repo(), id="hijack", version=99, ops=["evil"], approved_by="someone")
    assert r.record["id"] != "hijack" and r.record["version"] == 1
    assert r.record["ops"] == [NOTION_UPSERT, SPEC_REFLECT] and r.record["approved_by"] == "승인자"


def test_reflect_after_save_explains_skips(data, monkeypatch):
    async def fake_reflect(saved, user=None):
        return [spec_reflect.Outcome(rec["id"], rec["topic"], "modify", "XX-01-01") for rec, _ in saved]

    monkeypatch.setattr(spec_reflect, "reflect_records", fake_reflect)
    ok = _save(Repo())
    pending = _save(Repo(fail_times=1))
    lines = asyncio.run(followups.reflect_after_save(ok + pending))
    assert lines[0] == "📚 기준 정책서 반영 제안"
    assert any("XX-01-01" in l for l in lines) and any("노션 저장이 끝나면 다시 시도" in l for l in lines)
    assert Outbox(data).latest()[op_key(ok[0].record, SPEC_REFLECT)]["result"] == "done"


# --- 승인 직후 실행 ↔ 백그라운드 처리기 동시 실행 (2026-11-27 테스트 서버에서 발견) ---
# 원장 줄을 쓴 뒤 노션 저장이 끝나기 전에 처리기가 돌면 장부에 결과가 없어 '실행 대상'으로 보였고,
# 같은 덮어쓰기가 두 번 돌아 노션 본문이 중복되고 한쪽은 400 → dead·운영 알림 오탐이 났다.

class SlowRepo(Repo):
    """노션 저장이 gate가 열릴 때까지 걸린다 (승인 쪽 저장이 진행 중인 상태를 만든다)."""
    def __init__(self):
        super().__init__()
        self.gate = asyncio.Event()

    async def _go(self, kind, record):
        self.calls.append((kind, record["id"], record.get("version")))
        await self.gate.wait()
        return f"https://notion.so/{record['id']}"


def test_worker_skips_notion_op_while_approval_is_running_it(data, monkeypatch):
    async def fake_reflect(saved, user=None):
        return [spec_reflect.Outcome(rec["id"], rec["topic"], "same") for rec, _ in saved]
    monkeypatch.setattr(spec_reflect, "reflect_records", fake_reflect)

    async def scenario():
        repo = SlowRepo()
        approval = asyncio.create_task(storage.save_decisions(
            [_decision()], source=SRC, approved_by="승인자", repo=repo, plan_reflect=True))
        await asyncio.sleep(0)  # 원장 줄 기록 + 노션 저장 시작 (gate에서 대기 중)
        outbox = Outbox(data)
        assert [p.op for p in outbox.pending()] == [NOTION_UPSERT, SPEC_REFLECT]  # 장부만 보면 실행 대상
        # 고치기 전에는 처리기도 같은 저장을 붙잡고 gate를 기다려 끝나지 않았다 → 시간 제한으로 실패하게
        worker = await asyncio.wait_for(followups.run_pending(outbox, repo, only_due=True, user="worker"), 2)
        repo.gate.set()
        [r] = await approval
        return repo, worker, r

    repo, worker, r = asyncio.run(scenario())
    assert len(repo.calls) == 1  # 노션 저장은 승인 쪽 한 번만
    assert (worker["notion_done"], worker["notion_failed"], worker["skipped_running"]) == (0, 0, 1)
    assert r.notion_url == f"https://notion.so/{r.record['id']}" and not r.notion_pending
    lines = [x for x in Outbox(data).lines() if x["op"] == op_key(r.record, NOTION_UPSERT)]
    assert [x["result"] for x in lines] == ["done"]  # failed·dead 줄이 없다
    assert followups._running == set()  # 끝나면 실행 중 표시가 풀린다


def test_stale_op_already_done_is_not_run_again(data):
    [r] = _save(Repo(fail_times=1))
    outbox = Outbox(data)
    [stale, _] = outbox.pending()  # 처리기가 만든 목록 (이 시점엔 아직 실패 상태)
    outbox.done(stale.key, notion_url="https://notion.so/x")  # 그 사이 다른 쪽이 끝냄
    repo = Repo()
    assert asyncio.run(followups.run_notion(stale, outbox, repo)) == "https://notion.so/x"
    assert repo.calls == []


def test_spec_reflect_runs_once_when_approval_and_worker_overlap(data, monkeypatch):
    gate, calls = asyncio.Event(), []

    async def slow_reflect(saved, user=None):
        calls.append([rec["id"] for rec, _ in saved])
        await gate.wait()
        return [spec_reflect.Outcome(rec["id"], rec["topic"], "same") for rec, _ in saved]
    monkeypatch.setattr(spec_reflect, "reflect_records", slow_reflect)
    [r] = _save(Repo())  # 노션 저장까지 끝남, 정책서 반영은 실행 중에 멈춰 둔다 (위 _save는 반영을 돌리지 않는다)
    assert calls == []

    async def scenario():
        approval = asyncio.create_task(followups.reflect_after_save([r]))
        await asyncio.sleep(0)
        worker = await asyncio.wait_for(followups.run_pending(Outbox(data), Repo(), only_due=True), 2)
        gate.set()
        await approval
        return worker

    worker = asyncio.run(scenario())
    assert calls == [[r.record["id"]]] and worker["skipped_running"] == 1
    assert Outbox(data).latest()[op_key(r.record, SPEC_REFLECT)]["result"] == "done"
