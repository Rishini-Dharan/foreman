"""Retrieval eval for Foreman memory: recall@k / MRR of indexing variants on query sets.

  python bench/retrieval_eval.py VAULT dev.json test.json --cache emb_cache.json

Query files: [{"q": "...", "doc": "relative/path.md"}]. A hit = any of the top-k results
comes from the expected note. Each variant is indexed into its own temporary SQLite DB
(the real index is never touched); embeddings are cached by text hash across variants.
Tune on the dev set; report the held-out test set separately.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from foreman.memory import Memory, default_embedder  # noqa: E402

VARIANTS = {
    "v0 baseline":        dict(contextual=False, max_chars=1200),
    "v1 +context":        dict(contextual=True, max_chars=1200),
    "v2 small chunks":    dict(contextual=False, max_chars=500),
    "v3 context+small":   dict(contextual=True, max_chars=500),
    "v4 v3 + 2/note":     dict(contextual=True, max_chars=500, per_doc=2),
    "v5 v3 + 1/note":     dict(contextual=True, max_chars=500, per_doc=1),
}


class CachedEmbedder:
    def __init__(self, inner, path: Path):
        self.inner, self.path = inner, path
        self.cache = json.loads(path.read_text()) if path.exists() else {}
        self.calls = 0

    def __call__(self, texts: list[str]) -> list[list[float]]:
        keys = [hashlib.sha256(t.encode()).hexdigest() for t in texts]
        missing = [i for i, k in enumerate(keys) if k not in self.cache]
        if missing:
            self.calls += 1
            for i, v in zip(missing, self.inner([texts[i] for i in missing])):
                self.cache[keys[i]] = v
        return [self.cache[k] for k in keys]

    def save(self):
        self.path.write_text(json.dumps(self.cache))


def evaluate(mem: Memory, queries: list[dict], k: int = 6) -> dict:
    ranks = []
    for q in queries:
        refs = [h.ref for h in mem.search(q["q"], k)]
        ranks.append(refs.index(q["doc"]) + 1 if q["doc"] in refs else None)
    n = len(queries)
    return {"r@1": sum(r == 1 for r in ranks) / n,
            "r@3": sum(r is not None and r <= 3 for r in ranks) / n,
            "r@6": sum(r is not None for r in ranks) / n,
            "mrr": sum(1 / r for r in ranks if r) / n,
            "ranks": ranks}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("vault")
    ap.add_argument("sets", nargs="+")
    ap.add_argument("--cache", default="emb_cache.json")
    ap.add_argument("--only", help="comma-separated variant names")
    a = ap.parse_args()
    inner = default_embedder()
    if inner is None:
        print("needs an embedding key (OPENROUTER_API_KEY or OPENAI_API_KEY)")
        return 2
    emb = CachedEmbedder(inner, Path(a.cache))
    sets = {Path(s).stem: json.loads(Path(s).read_text(encoding="utf-8")) for s in a.sets}
    names = a.only.split(",") if a.only else list(VARIANTS)
    print(f"{'variant':<20}" + "".join(f"{s + ' r@1':>12}{'r@3':>6}{'r@6':>6}{'mrr':>6}" for s in sets))
    for name in names:
        db = sqlite3.connect(":memory:")
        mem = Memory(db, emb, **VARIANTS[name])
        stats = mem.index_vault(Path(a.vault))
        row = f"{name:<20}"
        for sname, qs in sets.items():
            r = evaluate(mem, qs)
            row += f"{r['r@1']:>12.2f}{r['r@3']:>6.2f}{r['r@6']:>6.2f}{r['mrr']:>6.2f}"
        print(row + f"   ({mem.stats()['chunks']} chunks)", flush=True)
        db.close()
    emb.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
