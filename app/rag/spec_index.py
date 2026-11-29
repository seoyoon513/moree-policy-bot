"""정책서(기능명세서) → 검색 문서 (EXPERIMENTS 4-1).

결정 DB만 검색하면 "정리 안 된 건 없는 것"처럼 답한다. 노션 정책서가 기준 문서이므로 같이 인덱싱한다.
- 정책 하나(표의 한 행) = 문서 하나. 로더(spec_loader)가 이미 정책 ID 단위로 쪼개 준다.
- page_id를 정책서 페이지가 아니라 **행(block_id)** 으로 둔다. 검색의 '페이지당 1개' 중복 제거가
  정책서 한 페이지를 결과 1개로 합쳐버리지 않게 하기 위해서다.
- 링크는 그 행으로 바로 가는 노션 앵커(#block_id). 출처 표시와 반영 제안 위치가 같은 단위가 된다.
- 기획서(제목 "[영역-기능] 이름 버전")도 같이 넣고 spec_kind="기획"·버전을 붙인다. 답변이 "현재 정책"과
  "N 버전 기획(미출시)"을 구분하고, 정책서 매칭이 기획서 줄도 후보로 보게 하려고.
- 정책서마다 개요 문서 하나(개요 표·화면 목록·Figma 링크)도 넣는다. 줄이 아직 적은 기획서도
  "인기 지역 바로가기" 같은 기능 이름으로 찾히게 하려고.
LLM 호출이 없어서 사용량 기록 대상이 아니다 (임베딩은 ingest가 기록).
"""
import asyncio
import logging

from shared.config import Settings
from app.rag.models import PolicyDocument
from app.rag.spec_loader import SpecDocument, SpecEntry, area_code, load_spec

log = logging.getLogger("policy-api")

SPEC_PREFIX = "spec-"


def _anchor(doc: SpecDocument, block_id: str) -> str:
    base = doc.url or f"https://www.notion.so/{doc.page_id.replace('-', '')}"
    return f"{base.split('#')[0]}#{block_id.replace('-', '')}"


def entry_title(e: SpecEntry) -> str:
    if e.policy_id:
        return f"{e.policy_id} {e.name}".strip()
    heading = e.section_path.rsplit(" #", 1)[0].split(" > ")[-1]  # ID 없는 표(공통 규칙): 소속 제목 + 행 이름
    return f"{heading} · {e.name}".strip(" ·")


KIND_LABEL = {"base": "기준", "plan": "기획"}


def _spec_meta(doc: SpecDocument, area: str) -> dict:
    return {"doc_type": "정책서", "area": area, "spec_title": doc.title,
            "spec_kind": KIND_LABEL.get(doc.kind, doc.kind), "spec_code": doc.code, "spec_version": doc.version}


def entry_to_document(doc: SpecDocument, e: SpecEntry, area: str = "") -> PolicyDocument:
    return PolicyDocument(
        page_id=f"{SPEC_PREFIX}{e.block_id}",
        title=entry_title(e),
        url=_anchor(doc, e.block_id),
        body=e.body,
        metadata=_spec_meta(doc, area) | {
            "policy_id": e.policy_id or "",
            "screen": e.screen_title,
            "version_tags": ",".join(e.tags),
            "spec_edited": e.last_edited[:10],
            "last_edited": e.last_edited,
        },
    )


def overview_document(doc: SpecDocument, area: str = "") -> PolicyDocument | None:
    """정책서 하나의 개요 (종류·버전·개요 표·화면 목록·Figma 링크). 내용이 없으면 None."""
    lines = [f"{k}: {v}" for k, v in doc.overview.items()]
    lines += [f"화면 {sid}: {s['title']}" + (f" — {s['purpose']}" if s.get("purpose") else "")
              for sid, s in doc.screens.items()]
    if not lines:
        return None
    head = f"종류: {'기획서 ' + doc.version + ' (출시 전, 기준 정책서에 병합 예정)' if doc.kind == 'plan' else '기준 정책서'}"
    body = "\n".join([head] + lines + [f"Figma: {u}" for u in doc.links[:3]])
    return PolicyDocument(page_id=f"{SPEC_PREFIX}doc-{doc.page_id}", title=f"{doc.title} · 개요", url=doc.url,
                          body=body, metadata=_spec_meta(doc, area) | {"policy_id": "", "screen": "",
                                                                       "last_edited": ""})


def spec_documents(doc: SpecDocument, areas: list[str]) -> list[PolicyDocument]:
    # 정책서 하나를 여러 영역이 같이 쓰면 영역을 특정할 수 없다 → 비워서 영역 필터에 걸리지 않게
    area = areas[0] if len(areas) == 1 else ""
    out = [entry_to_document(doc, e, area) for e in doc.entries if e.body.strip() or e.name.strip()]
    overview = overview_document(doc, area)
    return out + ([overview] if overview else [])


def main_prefix(doc: SpecDocument) -> str:
    """기준 정책서의 영역 코드 = 가장 많이 쓰인 ID 접두어 (리뷰 → RV)."""
    codes = [area_code(e.policy_id) for e in doc.entries if e.policy_id]
    return max(set(codes), key=codes.count) if codes else ""


def resolve_areas(docs: list[tuple[SpecDocument, list[str]]]) -> list[tuple[SpecDocument, list[str]]]:
    """설정에 영역이 없는 정책서(자동 발견)의 영역을 정한다.
    기준 정책서 = 자기 제목, 기획서 = 같은 영역 코드를 쓰는 기준 정책서의 영역 (EX-PR → EX → 탐험/지도·검색)."""
    by_code: dict[str, str] = {}
    for doc, areas in docs:
        if doc.kind == "base" and (code := main_prefix(doc)):
            by_code.setdefault(code, areas[0] if len(areas) == 1 else doc.title)
    out = []
    for doc, areas in docs:
        if not areas:
            area = by_code.get(area_code(doc.code), "") if doc.kind == "plan" else by_code.get(main_prefix(doc), "")
            areas = [area] if area else []
        out.append((doc, areas))
    return out


def duplicate_ids(docs: list[SpecDocument]) -> dict[str, list[str]]:
    """여러 정책서에 같은 정책 ID가 있는 경우 (병합 중이거나 복사본이 남은 경우) → ID: [정책서 제목들]."""
    seen: dict[str, list[str]] = {}
    for doc in docs:
        for pid in doc.by_id():
            seen.setdefault(pid, []).append(doc.title)
    return {pid: titles for pid, titles in seen.items() if len(titles) > 1}


def spec_pages(settings: Settings) -> dict[str, list[str]]:
    """정책서 페이지 ID → 그 정책서를 쓰는 기능영역들 ("*"는 기본 정책서라 영역에서 뺀다).
    같은 NOTION_SPEC_PAGES 값을 Settings.spec_pages_by_area()(봇의 반영 제안용)와 반대 방향으로 본 것.
    노션 ID 파싱이 필요해서 shared가 아니라 API 쪽에 둔다."""
    from app.notion.client import notion_id
    out: dict[str, list[str]] = {}
    for area, page in settings.spec_pages_by_area().items():
        areas = out.setdefault(notion_id(page), [])
        if area != "*":
            areas.append(area)
    return out


async def discover_spec_pages(client, root_id: str) -> list[str]:
    """정책서 모음 페이지 아래의 페이지 ID들. 토글·컬럼 안의 페이지는 포함하고, 페이지 안의 페이지(첨부 자료)는
    들어가지 않는다. 정책서인지(정책 ID가 있는지)는 읽어 본 뒤 _load_all이 거른다."""
    found: list[str] = []

    async def walk(block_id: str) -> None:
        cursor = None
        while True:
            kw = {"block_id": block_id, "page_size": 100} | ({"start_cursor": cursor} if cursor else {})
            res = await client.blocks.children.list(**kw)
            for b in res["results"]:
                if b["type"] == "child_page":
                    found.append(b["id"].replace("-", ""))
                elif b.get("has_children") and b["type"] != "child_database":
                    await walk(b["id"])
            if not res.get("has_more"):
                return
            cursor = res["next_cursor"]

    await walk(root_id)
    return list(dict.fromkeys(found))


async def load_specs(settings: Settings, client=None) -> list[tuple[SpecDocument, list[str]]]:
    """설정(NOTION_SPEC_PAGES) + 모음 페이지(NOTION_SPEC_ROOT)에서 찾은 정책서를 읽는다 → [(정책서, 영역들)].
    모음 페이지에서 찾았는데 정책 ID가 하나도 없는 페이지(안내문·미분류 제안 등)는 뺀다."""
    from app.notion.client import new_async_client, notion_id
    client = client or new_async_client(settings.notion_token)  # asyncio.run마다 새 루프라 공용 클라이언트를 쓰지 않는다
    pages = spec_pages(settings)
    discovered = []
    if settings.notion_spec_root:
        discovered = [p for p in await discover_spec_pages(client, notion_id(settings.notion_spec_root))
                      if p not in pages]
    out: list[tuple[SpecDocument, list[str]]] = []
    for page_id, areas in pages.items():
        out.append((await load_spec(client, page_id, f"{settings.data_dir}/spec"), areas))
    for page_id in discovered:
        doc = await load_spec(client, page_id, f"{settings.data_dir}/spec")
        if doc.by_id():
            out.append((doc, []))
    out = resolve_areas(out)
    dup = duplicate_ids([d for d, _ in out])
    if dup:  # 주기 동기화마다 남으므로 한 줄로
        examples = "; ".join(f"{pid}: {', '.join(t)}" for pid, t in list(dup.items())[:3])
        log.warning("같은 정책 ID가 여러 정책서에 %d개 (예: %s) — 병합이 끝난 기획서·복사본은 모음 페이지 밖으로",
                    len(dup), examples)
    return out


async def _load_all(settings: Settings) -> list[PolicyDocument]:
    docs: list[PolicyDocument] = []
    for spec, areas in await load_specs(settings):
        docs += spec_documents(spec, areas)
    return docs


def load_spec_documents(settings: Settings) -> list[PolicyDocument]:
    """설정된 정책서를 모두 읽는다. 블록은 페이지 수정 시각 기준으로 data/spec에 캐시된다 (반영 제안과 공용)."""
    if not (settings.spec_index_enabled and settings.notion_token
            and (settings.notion_spec_pages or settings.notion_spec_root)):
        return []
    return asyncio.run(_load_all(settings))
