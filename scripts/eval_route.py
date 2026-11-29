"""멘션 질문 앞단 분류(EXPERIMENTS 5) 평가.

    python -m scripts.eval_route                 # eval/route_labels.jsonl (없으면 .example)
    python -m scripts.eval_route --file <경로>

라벨 형식: {"id", "text", "route": policy|chitchat|summarize|code|offtopic, "context"(선택)}
실제 디스코드 메시지로 만든 라벨은 팀 정보라 eval/route_labels.jsonl(gitignore)에 둔다.
가장 중요한 숫자는 '정책 질문을 놓친 수'(policy → 다른 것). 0이어야 켤 수 있다.
결과는 eval/results/route-<시각>.json. Haiku 호출이라 사용량에 feature=route로 남는다.
"""
import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from app.jsonl import read_lines
from app.rag.question_router import ROUTES, QuestionRouter
from shared.config import get_settings


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in read_lines(path) if line.strip()]


def score(items: list[dict], predicted: list[str]) -> dict:
    gold = [it["route"] for it in items]
    pairs = Counter(zip(gold, predicted))
    per_route = {r: {"total": gold.count(r), "correct": pairs[(r, r)]} for r in ROUTES if gold.count(r)}
    return {
        "n": len(items),
        "accuracy": round(sum(g == p for g, p in zip(gold, predicted)) / len(items), 4) if items else 0,
        "policy_missed": sum(1 for g, p in zip(gold, predicted) if g == "policy" and p != "policy"),
        "sent_to_policy": sum(1 for g, p in zip(gold, predicted) if g != "policy" and p == "policy"),
        "per_route": per_route,
        "confusion": {f"{g}→{p}": n for (g, p), n in sorted(pairs.items()) if g != p},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", type=Path)
    args = ap.parse_args()
    path = args.file or (Path("eval/route_labels.jsonl") if Path("eval/route_labels.jsonl").exists()
                         else Path("eval/route_labels.example.jsonl"))
    s = get_settings()
    if not s.anthropic_api_key:
        raise SystemExit("ANTHROPIC_API_KEY가 필요해요.")
    router = QuestionRouter(s.anthropic_api_key, s.route_model)
    items = load(path)
    predicted, cost, latency, rows = [], 0.0, 0, []
    for it in items:
        out = router.classify(it["text"], it.get("context"), user="eval")
        predicted.append(out.route)
        cost += out.usage.cost_usd if out.usage else 0
        latency += out.usage.latency_ms if out.usage else 0
        rows.append({"id": it["id"], "gold": it["route"], "pred": out.route, "reply": out.reply,
                     "fallback": out.fallback})
        mark = "✅" if out.route == it["route"] else "❌"
        print(f"{mark} {it['id']:4} {it['route']:9} → {out.route:9} {it['text'][:40]}")
    result = score(items, predicted) | {"file": str(path), "model": s.route_model, "cost_usd": round(cost, 5),
                                        "avg_latency_ms": latency // max(len(items), 1)}
    print(json.dumps({k: v for k, v in result.items() if k != "per_route"}, ensure_ascii=False, indent=1))
    out_dir = Path("eval/results")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"route-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.json"
    out.write_text(json.dumps(result | {"rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"저장: {out}")


if __name__ == "__main__":
    main()
