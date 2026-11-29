"""JSONL은 \\n으로만 나눈다 — 기록 안의 U+2028(디스코드 메시지에서 옴)이 줄을 쪼개 기록이 사라지던 문제."""
import json

from app.discussions import DiscussionLog
from app.jsonl import split_lines
from app.ledger import Ledger
from app.outbox import Outbox

LS = " "   # LINE SEPARATOR: json.dumps(ensure_ascii=False)가 이스케이프하지 않는다


def test_split_lines_only_on_newline():
    assert split_lines(f"a{LS}b\nc\x0cd\n") == [f"a{LS}b", "c\x0cd"]
    assert split_lines("") == [] and split_lines("x") == ["x"]


def test_ledger_keeps_records_with_line_separator(tmp_path):
    led = Ledger(tmp_path)
    led.append({"id": "a", "version": 1, "area": "리뷰", "decision": f"첫 줄{LS}둘째 줄"})
    led.append({"id": "b", "version": 1, "area": "리뷰", "decision": "보통"})
    assert [r["id"] for r in led.records()] == ["a", "b"] and led.broken == 0
    led.rewrite(lambda r: r | {"area": "북마크"})
    assert [r["decision"] for r in led.records()] == [f"첫 줄{LS}둘째 줄", "보통"]


def test_discussion_compact_does_not_drop_messages_with_line_separator(tmp_path):
    log = DiscussionLog(tmp_path)
    log.upsert([{"message_id": "1", "thread_id": "t", "content": f"위{LS}아래", "created_at": "2026-11-20T10:00:00+00:00"}])
    log.compact()
    assert [m["content"] for m in log.messages()] == [f"위{LS}아래"]


def test_outbox_reads_lines_with_line_separator(tmp_path):
    ob = Outbox(tmp_path)
    ob.path.parent.mkdir(parents=True, exist_ok=True)
    ob.path.write_text(json.dumps({"key": "k", "record_id": "a", "op": "notion_upsert", "result": "failed",
                                   "error": f"x{LS}y"}, ensure_ascii=False) + "\n", encoding="utf-8")
    assert [v["error"] for v in ob.latest().values()] == [f"x{LS}y"]
