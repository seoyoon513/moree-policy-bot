"""기획서(새 기획을 먼저 따로 쓰는 정책서) 로더 테스트. 네트워크 없음, 내용은 가짜.

규칙 (2026-11-27): 기획서 제목 "[영역-기능] 이름 버전", ID = 영역-기능-화면-줄 (XX-PR-01-04).
기준 정책서 ID(XX-04-01 = 영역-화면-줄)와는 두 번째 칸이 글자인지 숫자인지로 구분된다."""
import asyncio

import pytest

from shared.config import Settings
from app.rag import spec_index
from app.rag.generator import build_context
from app.rag.models import SearchHit
from app.rag.spec_loader import POLICY_ID_RE, SCREEN_HEADING_RE, area_code, classify_title, parse_tree
from test_spec_reflect import heading, row, table


def _page(title: str) -> dict:
    return {"id": "plan-1", "url": "https://notion.so/plan-1",
            "properties": {"title": {"type": "title", "title": [{"plain_text": title}]}}}


def plan_blocks():
    figma = {"id": "fig", "type": "heading_3",
             "heading_3": {"rich_text": [{"plain_text": "Figma 바로가기", "href": "https://www.figma.com/design/abc?node-id=1-2"}],
                           "color": "default"}}
    return [
        figma,
        heading(2, "1. 개요"),
        table(row("항목", "내용"), row("기능명", "가짜 바로가기"), row("한 줄 정의", "지도에서 지역으로 바로 이동")),
        heading(2, "2. 화면 목록"),
        table(row("화면 ID", "화면명", "비고"), row("XX-PR-00", "진입 버튼", ""), row("XX-PR-01", "모달", "칩 목록")),
        heading(2, "3. 화면별 상세 명세"),
        heading(3, "XX-PR-01. 모달", children=[
            table(row("항목", "내용"), row("화면 목적", "지역 칩 고르기")),
            table(row("화면 ID", "기능명", "상세 설명"),
                  row("XX-PR-01-01", "모달 구성", "중앙 모달"),
                  row("XX-PR-01-04", "칩 선택", "모달 닫힘 → 이동, 필터 초기화")),
        ]),
    ]


@pytest.mark.parametrize("pid", ["XX-04", "XX-04-01", "XX-PR-01", "XX-PR-01-04", "SET-01-02"])
def test_policy_id_accepts_base_and_plan_forms(pid):
    assert POLICY_ID_RE.match(pid)


@pytest.mark.parametrize("pid", ["XX-PR", "XX-4-01", "xx-04", "XX-PR-01-04-01", "화면 ID"])
def test_policy_id_rejects_others(pid):
    assert not POLICY_ID_RE.match(pid)


def test_screen_heading_reads_plan_screen_but_not_base_row():
    assert SCREEN_HEADING_RE.match("XX-PR-01. 모달").group(1) == "XX-PR-01"
    assert SCREEN_HEADING_RE.match("XX-04. 상세").group(1) == "XX-04"
    assert not SCREEN_HEADING_RE.fullmatch("XX-04-01")  # 기준 줄 ID는 화면 목록 표로 오인하지 않는다


def test_plan_document_rows_screens_overview_and_links():
    doc = parse_tree(_page("[XX-PR] 가짜-바로가기 1.4.0"), plan_blocks())
    assert (doc.kind, doc.code, doc.version) == ("plan", "XX-PR", "1.4.0")
    assert list(doc.by_id()) == ["XX-PR-01-01", "XX-PR-01-04"]
    e = doc.by_id()["XX-PR-01-04"]
    assert (e.screen_id, e.name) == ("XX-PR-01", "칩 선택")
    assert set(doc.screens) == {"XX-PR-00", "XX-PR-01"} and doc.screens["XX-PR-01"]["purpose"] == "지역 칩 고르기"
    assert doc.overview == {"기능명": "가짜 바로가기", "한 줄 정의": "지도에서 지역으로 바로 이동"}
    assert doc.links == ["https://www.figma.com/design/abc?node-id=1-2"]
    assert doc.warnings == []


def test_classify_title():
    assert classify_title("리뷰", ["RV-03-04"]) == ("base", "", None)
    assert classify_title("[탐험,마이홈] 북마크 기능명세서 1.4.0", ["BM-01-01"]) == ("base", "", None)
    assert classify_title("[XX-PR] 새 기능 1.4.0", []) == ("plan", "XX-PR", None)  # ID를 아직 안 붙인 기획서
    kind, code, warning = classify_title("[EX-MY] 북마크 기능명세서 1.4.0", ["BM-01-01", "BM-02-01"])
    assert (kind, code) == ("base", "") and "EX-MY" in warning and "BM" in warning


def test_area_code_is_first_segment():
    assert area_code("EX-PR-01-04") == "EX" and area_code("RV-03-04") == "RV" and area_code("SET-01") == "SET"


def test_base_document_is_unchanged_by_wider_ids():
    """기준 정책서(영역-화면-줄)는 넓힌 정규식에서도 그대로 읽힌다."""
    blocks = [heading(3, "XX-04. 상세", children=[
        table(row("화면 ID", "기능명", "상세 설명"), row("XX-04-01", "정렬", "최신순"), row("", "", "거리순 추가"))])]
    doc = parse_tree(_page("가짜 영역"), blocks)
    assert doc.kind == "base" and list(doc.by_id()) == ["XX-04-01"]
    assert "거리순" in doc.by_id()["XX-04-01"].body  # 빈 ID 칸 = 위 정책에 이어지는 내용 (기존 동작)


# --- 검색 인덱스 (spec_index) ---


def _base_doc(title="가짜 탐험", page="base-1"):
    blocks = [heading(3, "XX-04. 상세", children=[
        table(row("화면 ID", "기능명", "상세 설명"), row("XX-04-01", "필터", "이 지역에서 탐험 시 필터 유지"))])]
    return parse_tree({"id": page, "url": f"https://notion.so/{page}",
                       "properties": {"title": {"type": "title", "title": [{"plain_text": title}]}}}, blocks)


def test_plan_entries_carry_kind_and_version_and_get_overview_document():
    plan = parse_tree(_page("[XX-PR] 가짜-바로가기 1.4.0"), plan_blocks())
    docs = spec_index.spec_documents(plan, ["가짜 탐험"])
    rows = [d for d in docs if d.metadata["policy_id"]]
    assert [d.title for d in rows] == ["XX-PR-01-01 모달 구성", "XX-PR-01-04 칩 선택"]
    want = {"spec_kind": "기획", "spec_code": "XX-PR", "spec_version": "1.4.0", "area": "가짜 탐험", "doc_type": "정책서"}
    assert {k: rows[0].metadata[k] for k in want} == want
    [ov] = [d for d in docs if d.page_id == "spec-doc-plan-1"]
    assert "기획서 1.4.0" in ov.body and "화면 XX-PR-01: XX-PR-01. 모달 — 지역 칩 고르기" in ov.body
    assert "한 줄 정의: 지도에서 지역으로 바로 이동" in ov.body and "Figma: https://www.figma.com/" in ov.body


def test_areas_come_from_base_title_and_plan_code():
    base, plan = _base_doc(), parse_tree(_page("[XX-PR] 가짜-바로가기 1.4.0"), plan_blocks())
    other = parse_tree(_page("[ZZ-AB] 영역 없는 기획 1.4.0"), [])
    resolved = dict((d.title, a) for d, a in spec_index.resolve_areas([(base, []), (plan, []), (other, [])]))
    assert resolved == {"가짜 탐험": ["가짜 탐험"], "[XX-PR] 가짜-바로가기 1.4.0": ["가짜 탐험"],
                        "[ZZ-AB] 영역 없는 기획 1.4.0": []}
    # 설정(NOTION_SPEC_PAGES)에 영역이 있으면 그 이름을 쓴다
    resolved = dict((d.title, a) for d, a in spec_index.resolve_areas([(base, ["지도·탐색"]), (plan, [])]))
    assert resolved["[XX-PR] 가짜-바로가기 1.4.0"] == ["지도·탐색"]


def test_duplicate_ids_across_documents():
    assert spec_index.duplicate_ids([_base_doc("A", "a"), _base_doc("B", "b")]) == {"XX-04-01": ["A", "B"]}


class FakeBlocks:
    def __init__(self, tree: dict):
        self.tree = tree

    async def list(self, block_id, page_size=100, start_cursor=None):
        return {"results": self.tree.get(block_id, []), "has_more": False}


class FakeClient:
    def __init__(self, tree):
        self.blocks = type("B", (), {"children": FakeBlocks(tree)})()


def test_discover_finds_pages_inside_toggles_but_not_attachments():
    tree = {
        "root": [{"id": "p-1", "type": "child_page", "has_children": True},          # 첨부 자료가 있는 정책서
                 {"id": "tog", "type": "toggle", "has_children": True},
                 {"id": "db", "type": "child_database", "has_children": True}],
        "tog": [{"id": "p-2", "type": "child_page", "has_children": False}],
        "p-1": [{"id": "p-attach", "type": "child_page", "has_children": False}],  # 들어가지 않는다
    }
    assert asyncio.run(spec_index.discover_spec_pages(FakeClient(tree), "root")) == ["p1", "p2"]


def test_load_specs_keeps_only_pages_with_policy_ids(monkeypatch, tmp_path):
    root = "a" * 32
    docs = {"p1": _base_doc(), "p2": parse_tree(_page("[XX-PR] 가짜-바로가기 1.4.0"), plan_blocks()),
            "p3": parse_tree(_page("정책서 미분류 제안"), [])}

    async def fake_discover(client, root_id):
        assert root_id == root
        return list(docs)

    async def fake_load(client, page_id, cache_dir):
        return docs[page_id]

    monkeypatch.setattr(spec_index, "discover_spec_pages", fake_discover)
    monkeypatch.setattr(spec_index, "load_spec", fake_load)
    s = Settings(_env_file=None, notion_spec_root=f"https://www.notion.so/x-{root}", data_dir=str(tmp_path))
    out = asyncio.run(spec_index.load_specs(s, client=object()))
    assert [(d.title, d.kind, a) for d, a in out] == [("가짜 탐험", "base", ["가짜 탐험"]),
                                                     ("[XX-PR] 가짜-바로가기 1.4.0", "plan", ["가짜 탐험"])]


def test_answer_context_marks_plan_documents():
    hits = [SearchHit("spec-1", "XX-04-01 필터", "u1", "필터 유지", 0.9, {"doc_type": "정책서", "spec_kind": "기준"}),
            SearchHit("spec-2", "XX-PR-01-04 칩 선택", "u2", "필터 초기화", 0.8,
                      {"doc_type": "정책서", "spec_kind": "기획", "spec_version": "1.4.0"})]
    ctx = build_context(hits)
    assert '<doc id="1" kind="정책서" title' in ctx and '<doc id="2" kind="기획서" version="1.4.0" title' in ctx
