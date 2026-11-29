"""기능영역 재분류 반영 (scripts/reassign_areas.py). 노션은 가짜 클라이언트, 기록은 가짜 데이터."""
import asyncio
import json

import pytest

from app.ledger import Ledger
from app.notion import schema
from app.notion.decisions import NotionDecisionRepository
from scripts import reassign_areas as ra


def _rec(rid, area, version=1, **kw):
    return {"id": rid, "version": version, "area": area, "topic": f"주제 {rid}", "decision": "결정"} | kw


def _ledger(tmp_path):
    led = Ledger(tmp_path)
    for r in (_rec("a", "지도·탐색"), _rec("a", "지도·탐색", version=2), _rec("b", "북마크"), _rec("c", "행사 상세")):
        led.append(r)
    led.path.write_text(led.path.read_text() + "{깨진 줄\n")
    return led


def test_ledger_rewrite_changes_every_version_keeps_broken_lines_and_backs_up(tmp_path):
    led = _ledger(tmp_path)
    mapping = {"a": "탐험/지도·검색", "b": "북마크", "zzz": "기타"}
    assert ra.plan_ledger(led, mapping) == {("지도·탐색", "탐험/지도·검색"): 1}   # 현재 버전 기준, 같으면 제외
    before = led.path.read_text()
    changed, backup = ra.apply_ledger(led, mapping)
    assert changed == 2 and backup.read_text() == before                         # 버전 2줄 모두, 원본은 백업
    assert [(r["id"], r["version"], r["area"]) for r in led.records()] == [
        ("a", 1, "탐험/지도·검색"), ("a", 2, "탐험/지도·검색"), ("b", 1, "북마크"), ("c", 1, "행사 상세")]
    assert "{깨진 줄" in led.path.read_text() and len(led.versions()["a"]) == 2   # 새 버전 줄을 만들지 않는다
    assert ra.apply_ledger(led, mapping) == (0, None)                            # 다시 돌려도 그대로


def test_decision_copies_move_to_new_area_folder(tmp_path):
    old = tmp_path / "decisions" / "지도·탐색"
    old.mkdir(parents=True)
    (old / "20261026-1_a.json").write_text(json.dumps(_rec("a", "지도·탐색"), ensure_ascii=False))
    assert ra.move_copies(tmp_path, {"a": "탐험/지도·검색"}, apply=False) == 1 and old.exists()
    assert ra.move_copies(tmp_path, {"a": "탐험/지도·검색"}, apply=True) == 1
    moved = list((tmp_path / "decisions").glob("*/*.json"))
    assert len(moved) == 1 and json.loads(moved[0].read_text())["area"] == "탐험/지도·검색"
    assert not old.exists() and "/" not in moved[0].parent.name                  # 폴더 이름엔 / 를 쓰지 않는다


def test_mapping_rejects_areas_outside_the_list(tmp_path):
    p = tmp_path / "m.json"
    p.write_text(json.dumps([{"id": "a", "old": "x", "new": "없는 영역"}], ensure_ascii=False))
    with pytest.raises(SystemExit, match="없는 영역"):
        ra.load_mapping(p)


class _Pages:
    def __init__(self):
        self.updates = []

    async def update(self, page_id, properties):
        self.updates.append((page_id, properties))


class _DS:
    def __init__(self, pages):
        self.pages = pages

    async def query(self, data_source_id, page_size, filter):
        rid = filter["rich_text"]["equals"]
        p = self.pages.get(rid)
        return {"results": [p] if p else []}

    async def retrieve(self, data_source_id):
        props = {name: {} for name in schema.PROPERTIES}
        props[schema.AREA] = {"select": {"options": [{"name": a} for a in ra.AREAS]}}
        return {"properties": props}

    async def update(self, data_source_id, properties):
        raise AssertionError("선택지가 이미 다 있으면 스키마를 건드리지 않는다")


def test_notion_updates_only_the_area_of_pages_that_differ():
    pages = {"a": {"id": "p-a", "properties": {schema.AREA: {"select": {"name": "지도·탐색"}}}},
             "b": {"id": "p-b", "properties": {schema.AREA: {"select": {"name": "북마크"}}}}}
    client = type("C", (), {})()
    client.data_sources, client.pages = _DS(pages), _Pages()
    repo = NotionDecisionRepository(client, "ds")
    result = asyncio.run(ra.apply_notion(repo, {"a": "탐험/지도·검색", "b": "북마크", "zzz": "기타"}))
    assert result == {"updated": 1, "same": 1, "missing": 1}
    assert client.pages.updates == [("p-a", {schema.AREA: {"select": {"name": "탐험/지도·검색"}}})]
