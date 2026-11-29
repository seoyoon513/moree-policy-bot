"""기능영역 재분류 반영 — 영역 목록(shared/domain.AREAS)을 바꾼 뒤 기존 기록을 새 영역으로 옮긴다.

입력은 {"id": 기록 ID, "new": 새 영역} 목록 JSON (옛 영역·주제 같은 다른 키는 무시). 분류 자체는 사람이 검토한 결과를 쓴다.
바꾸는 곳:
  1) 원장(history.jsonl) — 그 기록의 모든 줄의 area. 원본은 history.jsonl.bak-<시각>으로 남는다
  2) data/decisions/<영역>/ 사본 — area를 고치고 새 영역 폴더로 옮긴다
  3) 노션 결정 DB — 기능영역 선택지를 먼저 맞추고(ensure_schema) 페이지의 기능영역만 바꾼다
검색 인덱스는 청크 머리말에 영역이 들어가 내용 해시가 바뀌므로, 처리기의 주기 동기화나 /admin/sync-jobs로 다시 들어간다.

실행 (어느 환경인지는 ENV_FILE로):
  ENV_FILE=.env.test python -m scripts.reassign_areas data/area-reclass/mapping.json            # 미리보기 (아무것도 안 바꿈)
  ENV_FILE=.env.test python -m scripts.reassign_areas data/area-reclass/mapping.json --apply
  ... --apply --no-notion                                                                      # 로컬만
"""
from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path

from app.ledger import Ledger
from shared.config import get_settings
from shared.domain import AREAS


def load_mapping(path: str | Path) -> dict[str, str]:
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    mapping = {r["id"]: r["new"] for r in rows}
    unknown = sorted({a for a in mapping.values() if a not in AREAS})
    if unknown:
        raise SystemExit(f"영역 목록에 없는 값: {unknown} (shared/domain.AREAS 확인)")
    return mapping


def plan_ledger(ledger: Ledger, mapping: dict[str, str]) -> Counter:
    """현재 버전 기준으로 무엇이 바뀌는지 (옛 → 새)."""
    return Counter((r["area"], mapping[r["id"]]) for r in ledger.current()
                   if r["id"] in mapping and r.get("area") != mapping[r["id"]])


def apply_ledger(ledger: Ledger, mapping: dict[str, str]) -> tuple[int, Path | None]:
    def change(r: dict) -> dict | None:
        new = mapping.get(r["id"])
        return r | {"area": new} if new and r.get("area") != new else None
    return ledger.rewrite(change)


def move_copies(data_dir: str | Path, mapping: dict[str, str], apply: bool) -> int:
    """data/decisions/<영역>/*.json 사본의 area를 고치고 새 영역 폴더로 옮긴다. 옮긴(옮길) 파일 수."""
    from app.services.storage import _safe_dirname
    root = Path(data_dir) / "decisions"
    moved = 0
    for path in sorted(root.glob("*/*.json")) if root.exists() else []:
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        new = mapping.get(r.get("id"))
        if not new or r.get("area") == new:
            continue
        moved += 1
        if apply:
            target = root / _safe_dirname(new) / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(r | {"area": new}, ensure_ascii=False, indent=2), encoding="utf-8")
            path.unlink()
            if not any(path.parent.iterdir()):
                path.parent.rmdir()
    return moved


async def apply_notion(repo, mapping: dict[str, str]) -> Counter:
    added = await repo.ensure_schema()
    if added:
        print(f"  노션 선택지 추가: {', '.join(added)}")
    result: Counter = Counter()
    for n, (rid, area) in enumerate(mapping.items(), start=1):
        result[await repo.set_area(rid, area)] += 1
        if n % 50 == 0:
            print(f"  노션 {n}/{len(mapping)} …")
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mapping")
    ap.add_argument("--apply", action="store_true", help="실제로 바꾼다 (없으면 미리보기)")
    ap.add_argument("--no-notion", action="store_true", help="노션은 건드리지 않는다")
    args = ap.parse_args()

    s = get_settings()
    mapping = load_mapping(args.mapping)
    ledger = Ledger(s.data_dir)
    current = {r["id"] for r in ledger.current()}
    print(f"[{s.app_env}] 데이터 {s.data_dir} · 재분류 {len(mapping)}건 "
          f"(원장에 있는 것 {len(current & set(mapping))} · 원장에 없는 것 {len(set(mapping) - current)} · "
          f"재분류에 없는 원장 기록 {len(current - set(mapping))})")
    plan = plan_ledger(ledger, mapping)
    for (old, new), k in plan.most_common():
        print(f"  {old} → {new}: {k}")
    print(f"원장 현재 버전 {sum(plan.values())}건 · 결정 사본 {move_copies(s.data_dir, mapping, apply=False)}개가 바뀜")
    if not args.apply:
        print("미리보기만 했어요. 반영하려면 --apply")
        return

    changed, backup = apply_ledger(ledger, mapping)
    print(f"✅ 원장 {changed}줄 변경 (백업 {backup})" if changed else "✅ 원장: 바꿀 줄 없음")
    print(f"✅ 결정 사본 {move_copies(s.data_dir, mapping, apply=True)}개 이동")
    if args.no_notion:
        return
    from app.notion.decisions import get_decision_repository
    repo = get_decision_repository(s)
    if repo is None:
        print("노션 미설정 — 건너뜀")
        return
    result = asyncio.run(apply_notion(repo, mapping))
    print(f"✅ 노션: 변경 {result['updated']} · 이미 같음 {result['same']} · 페이지 없음 {result['missing']}")
    print("검색 인덱스는 다음 주기 동기화 때 반영돼요 (바로 하려면 POST /admin/sync-jobs).")


if __name__ == "__main__":
    main()
