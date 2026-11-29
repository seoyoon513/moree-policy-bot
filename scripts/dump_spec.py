"""정책서를 정책 ID 단위로 파싱한 결과를 출력한다 (3-2 확인용).

    python -m scripts.dump_spec              # .env NOTION_SPEC_PAGES의 모든 정책서
    python -m scripts.dump_spec <페이지 URL/ID> [--json]
    python -m scripts.dump_spec --root <모음 페이지 URL/ID>   # 자동 발견 결과 (기준/기획 · 영역 · 중복 ID)
"""
import argparse
import asyncio
import json

from app.rag.spec_loader import entry_dict, load_spec
from shared.config import get_settings
from app.notion.client import get_async_client as get_client, notion_id as extract_id

_s = get_settings()
DATA_DIR = _s.data_dir
NOTION_SPEC_PAGES = _s.spec_pages_by_area()


async def dump(page_ids: list[str], as_json: bool) -> None:
    for pid in page_ids:
        doc = await load_spec(get_client(), pid, f"{DATA_DIR}/spec")
        if as_json:
            print(json.dumps({"title": doc.title, "screens": doc.screens, "warnings": doc.warnings,
                              "entries": [entry_dict(e) for e in doc.entries]}, ensure_ascii=False, indent=1))
            continue
        ids = [e for e in doc.entries if e.policy_id]
        print(f"# {doc.title}  ({doc.url})")
        print(f"정책 ID {len(ids)}개 · ID 없는 항목 {len(doc.entries) - len(ids)}개 · 화면 {len(doc.screens)}개")
        for sid, s in doc.screens.items():
            print(f"\n## {s['title']}" + (f" — {s['purpose']}" if s["purpose"] else ""))
            for e in doc.entries:
                if e.screen_id == sid:
                    extra = []
                    if e.extra_block_ids:
                        extra.append(f"이어붙인 행 {len(e.extra_block_ids)}")
                    if e.duplicate_block_ids:
                        extra.append(f"중복 {len(e.duplicate_block_ids)}")
                    print(f"  {e.policy_id or '-':10} {e.name[:30]:30} {' · '.join(extra)}")
        others = [e for e in doc.entries if not e.screen_id]
        if others:
            print("\n## 화면 밖 항목")
            for e in others:
                print(f"  {e.policy_id or '-':10} {e.section_path[:50]} | {e.name[:30]}")
        if doc.warnings:
            print("\n⚠️ 경고")
            for w in doc.warnings:
                print(f"  - {w}")


async def dump_root(root: str) -> None:
    """NOTION_SPEC_ROOT로 무엇이 잡히는지 미리 본다 (설정 전 확인용)."""
    from app.notion.client import new_async_client
    from app.rag import spec_index
    s = _s.model_copy(update={"notion_spec_root": root, "notion_spec_pages": ""})
    specs = await spec_index.load_specs(s, client=new_async_client(s.notion_token))
    print(f"정책서 {len(specs)}개 (정책 ID가 없는 페이지는 제외)\n")
    for doc, areas in specs:
        kind = f"기획 {doc.code} {doc.version}" if doc.kind == "plan" else "기준"
        print(f"  [{kind:16}] {doc.title[:40]:40} 영역={areas[0] if areas else '-':14} "
              f"ID {len(doc.by_id()):3} · 화면 {len(doc.screens):2}" + (f" · 경고 {len(doc.warnings)}" if doc.warnings else ""))
    dup = spec_index.duplicate_ids([d for d, _ in specs])
    if dup:
        print(f"\n⚠️ 같은 정책 ID가 여러 정책서에: {len(dup)}개")
        for pid, titles in list(dup.items())[:5]:
            print(f"  {pid}: {' / '.join(titles)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("page", nargs="?", help="정책서 페이지 URL 또는 ID (없으면 NOTION_SPEC_PAGES 전부)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", help="정책서 모음 페이지: 자동 발견 결과만 요약")
    args = ap.parse_args()
    if args.root:
        asyncio.run(dump_root(extract_id(args.root)))
        return
    pages = [extract_id(args.page)] if args.page else list(NOTION_SPEC_PAGES.values())
    if not pages:
        raise SystemExit("정책서 페이지를 인자로 주거나 .env에 NOTION_SPEC_PAGES를 설정해 주세요.")
    asyncio.run(dump(pages, args.json))


if __name__ == "__main__":
    main()
