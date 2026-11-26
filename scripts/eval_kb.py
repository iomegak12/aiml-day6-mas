"""Evaluate the KB (CRAG) agent on data/eval/golden_set.json.

    uv run python scripts/eval_kb.py [--limit N] [--concurrency 6]

Metrics: citation hit-rate and MRR (answerable questions), correct refusal rate (unanswerable),
path distribution (kb vs ticket fallback vs insufficient). Results -> .state/eval_kb.json
"""

import argparse
import asyncio
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tac_copilot.config import DATA_DIR, STATE_DIR  # noqa: E402
from tac_copilot.kb.crag import answer  # noqa: E402


def rr(ids, expected) -> float:
    return next((1 / r for r, i in enumerate(ids, 1) if i in expected), 0.0)


async def main(limit: int | None, concurrency: int):
    golden = json.loads((DATA_DIR / "eval" / "golden_set.json").read_text(encoding="utf-8"))[:limit]
    sem = asyncio.Semaphore(concurrency)

    async def one(q):
        async with sem:
            f = q.get("filters") or {}
            try:
                kb = await answer(q["question"], f.get("product"), f.get("version"))
            except Exception as exc:  # keep going; count as a miss
                kb = {"sufficient": False, "citations": [], "path": [f"error: {exc}"]}
            exp = set(q["expected_doc_ids"])
            res = {"id": q["id"], "type": q["type"], "expected": sorted(exp), "citations": kb["citations"],
                   "sufficient": kb["sufficient"], "path": kb["path"]}
            if exp:
                res.update(hit=bool(exp & set(kb["citations"])), rr=rr(kb["citations"], exp))
            else:
                res.update(correct_refusal=not kb["sufficient"])
            print(f"{q['id']} {q['type']:<16} {'HIT ' if res.get('hit') or res.get('correct_refusal') else 'MISS'} "
                  f"cited={kb['citations'][:4]} expected={sorted(exp)[:3]}", flush=True)
            return res

    results = await asyncio.gather(*(one(q) for q in golden))
    answerable = [r for r in results if r["expected"]]
    unanswerable = [r for r in results if not r["expected"]]
    by_type = defaultdict(list)
    for r in answerable:
        by_type[r["type"]].append(r)
    summary = {
        "questions": len(results),
        "hit_rate": round(sum(r["hit"] for r in answerable) / max(len(answerable), 1), 3),
        "mrr": round(sum(r["rr"] for r in answerable) / max(len(answerable), 1), 3),
        "correct_refusal_rate": round(sum(r["correct_refusal"] for r in unanswerable) / max(len(unanswerable), 1), 3)
        if unanswerable else None,
        "by_type": {t: {"n": len(rs), "hit_rate": round(sum(r["hit"] for r in rs) / len(rs), 3)}
                    for t, rs in sorted(by_type.items())},
        "paths": dict(Counter(" -> ".join(r["path"]) for r in results).most_common(6)),
    }
    (STATE_DIR / "eval_kb.json").write_text(json.dumps({"summary": summary, "results": results}, indent=2),
                                            encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    ap.add_argument("--concurrency", type=int, default=6)
    a = ap.parse_args()
    asyncio.run(main(a.limit, a.concurrency))
