"""Automatic domains (`domains_by: auto`) by embedding similarity to the domain definitions.

Templates and the margin for second and third domains live in config.yaml (`classify`).
"""
from __future__ import annotations

import numpy as np

from . import store
from .core import Repo
from .embed import Cache, Ollama, embed_cached


def domain_texts(repo: Repo) -> dict[str, str]:
    tpl = repo.config["classify"]["domain_template"]
    out = {}
    for name, spec in repo.taxonomy["domains"].items():
        if name == "other":
            continue
        out[name] = tpl.format(domain=name.replace("-", " "), definition=spec.get("definition", ""),
                               keywords=", ".join(spec.get("keywords") or []))
    return out


def item_text(repo: Repo, rec: dict) -> str:
    tpl = repo.config["classify"]["item_template"]
    return tpl.format(name=rec.get("name", ""), kind=rec.get("kind", ""),
                      text=(rec.get("summary") or rec.get("description") or "").strip())


def pick(scores: np.ndarray, names: list[str], margin: float, max_domains: int) -> list[str]:
    order = np.argsort(-scores)
    best = float(scores[order[0]])
    chosen = [names[order[0]]]
    for i in order[1:max_domains]:
        if best - float(scores[i]) <= margin:
            chosen.append(names[i])
    return chosen


def classify(repo: Repo, embedder=None, redo: bool = False, log=print) -> dict:
    """Set domains for records without curated ones. `redo` recomputes existing auto domains too."""
    embedder = embedder or Ollama(repo)
    embedder.check()
    dom = domain_texts(repo)
    names = list(dom)
    cache = Cache(repo.path("embed_cache"))
    try:
        dvecs = embed_cached(embedder, cache, [dom[n] for n in names])
        by_file: dict = {}
        for rec in store.load_all(repo):
            by_file.setdefault(rec["_file"], []).append(rec)
        targets = [r for recs in by_file.values() for r in recs
                   if store.live(r) and r.get("domains_by") != "curated"
                   and (redo or not r.get("domains"))]
        if targets:
            log(f"classifying {len(targets)} records with {embedder.model} ...")
            ivecs = embed_cached(embedder, cache, [item_text(repo, r) for r in targets],
                                 progress=lambda d, n: log(f"  {d}/{n}") if n > 200 else None)
        else:
            ivecs = np.zeros((0, dvecs.shape[1] if dvecs.size else 0), np.float32)
    finally:
        cache.close()
    margin = float(repo.config["classify"].get("secondary_margin", 0.03))
    maxd = repo.limit("max_domains")
    changed = 0
    for rec, vec in zip(targets, ivecs):
        chosen = pick(dvecs @ vec, names, margin, maxd)
        if rec.get("domains") != chosen or rec.get("domains_by") != "auto":
            rec["domains"], rec["domains_by"] = chosen, "auto"
            changed += 1
    touched = {r["_file"] for r in targets}
    for path in touched:
        recs = by_file[path]
        sid = store.source_of_file(repo, path)
        store.write_source(repo, sid, recs)
    return {"classified": len(targets), "changed": changed}
