"""The vector index (`index/ingredients.sqlite`, outside git) and semantic search over it."""
from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path

import numpy as np

from . import store
from .core import RegistryError, Repo
from .embed import Cache, Ollama, embed_cached, text_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY, name TEXT, kind TEXT, source TEXT, url TEXT,
  domains TEXT, platforms TEXT, pricing TEXT, duplicate_of TEXT,
  stars INTEGER, snippet TEXT, text_hash TEXT, vec BLOB
);
"""


def document_text(repo: Repo, rec: dict) -> str:
    emb = repo.config["embedding"]
    text = (rec.get("summary") or rec.get("description") or "").strip()
    return emb["document_template"].format(
        name=rec.get("name", ""), kind=rec.get("kind", ""), text=text,
        domains=", ".join(rec.get("domains") or []) or "none",
        tags=", ".join(rec.get("tags") or []) or "none",
        platforms=", ".join(rec.get("platforms") or []) or "none")


def query_text(repo: Repo, query: str) -> str:
    return repo.config["embedding"]["query_template"].format(query=query.strip())


def _bar(items: list[str] | None) -> str:
    return "|" + "|".join(items or []) + "|" if items else ""


def _digest(hashes: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(hashes)).encode()).hexdigest()


def open_index(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path))
    db.executescript(SCHEMA)
    return db


def build(repo: Repo, embedder=None, log=print) -> dict:
    """Build or refresh the index; only records whose embedded text changed are re-embedded."""
    embedder = embedder or Ollama(repo)
    embedder.check()
    t0 = time.perf_counter()
    db = open_index(repo.path("index"))
    row = db.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
    if row and row[0] != embedder.model:
        log(f"index was built with {row[0]}; rebuilding for {embedder.model}")
        db.execute("DELETE FROM items")
    existing = dict(db.execute("SELECT id, text_hash FROM items"))
    recs = [r for r in store.load_all(repo) if store.live(r)]
    texts = {r["id"]: document_text(repo, r) for r in recs}
    hashes = {i: text_hash(t) for i, t in texts.items()}
    todo = [i for i in texts if existing.get(i) != hashes[i]]
    stale = [i for i in existing if i not in texts]
    if stale:
        db.executemany("DELETE FROM items WHERE id = ?", [(i,) for i in stale])
    vecs = {}
    if todo:
        log(f"embedding {len(todo)} of {len(texts)} records with {embedder.model} ...")
        cache = Cache(repo.path("embed_cache"))
        try:
            arr = embed_cached(embedder, cache, [texts[i] for i in todo],
                               progress=lambda d, n: log(f"  {d}/{n}") if n > 200 else None)
        finally:
            cache.close()
        vecs = dict(zip(todo, arr))
    snip = repo.limit("snippet_chars")
    for r in recs:
        iid = r["id"]
        desc = (r.get("summary") or r.get("description") or "")
        fields = (r.get("name"), r.get("kind"), r.get("source"), r.get("url"), _bar(r.get("domains")),
                  _bar(r.get("platforms")), r.get("pricing") or "", r.get("duplicate_of") or "",
                  int((r.get("popularity") or {}).get("stars") or 0), desc[:snip])
        if iid in vecs:
            db.execute("INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (iid, *fields, hashes[iid], vecs[iid].astype(np.float32).tobytes()))
        else:
            db.execute("UPDATE items SET name=?, kind=?, source=?, url=?, domains=?, platforms=?, pricing=?, "
                       "duplicate_of=?, stars=?, snippet=? WHERE id=?", (*fields, iid))
    db.execute("INSERT OR REPLACE INTO meta VALUES ('model', ?)", (embedder.model,))
    db.execute("INSERT OR REPLACE INTO meta VALUES ('digest', ?)", (_digest(list(hashes.values())),))
    db.commit()
    db.close()
    return {"records": len(texts), "embedded": len(todo), "removed": len(stale),
            "seconds": round(time.perf_counter() - t0, 1), "model": embedder.model}


def find(repo: Repo, query: str, *, kind=None, domain=None, platform=None, pricing=None,
         top: int | None = None, copies: bool = False, embedder=None) -> tuple[list[dict], list[str]]:
    """Return (results, warnings)."""
    path = repo.path("index")
    if not path.exists():
        raise RegistryError("no index yet - build it: tools/py tools/registry.py index")
    embedder = embedder or Ollama(repo)
    db = open_index(path)
    try:
        row = db.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
        if not row:
            raise RegistryError("the index is empty - build it: tools/py tools/registry.py index")
        if row[0] != embedder.model:
            raise RegistryError(f"the index was built with {row[0]}, this station uses {embedder.model}; "
                                "vectors of two models are never compared. Rebuild: tools/py tools/registry.py index")
        warnings = []
        recs = [r for r in store.load_all(repo) if store.live(r)]
        digest = _digest([text_hash(document_text(repo, r)) for r in recs])
        stored = db.execute("SELECT value FROM meta WHERE key = 'digest'").fetchone()
        if not stored or stored[0] != digest:
            warnings.append("the index is older than ingredients/ - refresh it: tools/py tools/registry.py index")
        where, args = [], []
        for col, val in (("kind", kind), ("pricing", pricing)):
            if val:
                where.append(f"{col} = ?")
                args.append(val)
        for col, val in (("domains", domain), ("platforms", platform)):
            if val:
                where.append(f"{col} LIKE ?")
                args.append(f"%|{val}|%")
        if not copies:
            where.append("(duplicate_of IS NULL OR duplicate_of = '')")
        sql = "SELECT id, name, kind, source, url, domains, platforms, pricing, duplicate_of, stars, snippet, vec FROM items"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = db.execute(sql, args).fetchall()
    finally:
        db.close()
    if not rows:
        return [], warnings
    qv = embedder.embed([query_text(repo, query)])[0]
    mat = np.vstack([np.frombuffer(r[-1], dtype=np.float32) for r in rows])
    scores = mat @ qv
    n = top or repo.limit("default_top")
    order = np.argsort(-scores)[:n]
    out = []
    for i in order:
        r = rows[int(i)]
        out.append({"score": round(float(scores[i]), 4), "id": r[0], "name": r[1], "kind": r[2],
                    "source": r[3], "url": r[4], "domains": [d for d in (r[5] or "").split("|") if d],
                    "platforms": [p for p in (r[6] or "").split("|") if p], "pricing": r[7] or None,
                    "duplicate_of": r[8] or None, "stars": r[9], "snippet": r[10]})
    return out, warnings
