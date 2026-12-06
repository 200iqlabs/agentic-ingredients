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

SCHEMA_VERSION = "3"
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY, name TEXT, kind TEXT, source TEXT, url TEXT,
  domains TEXT, platforms TEXT, pricing TEXT, price TEXT, duplicate_of TEXT,
  part_of TEXT, part_of_name TEXT, part_of_kind TEXT,
  stars INTEGER, access TEXT, snippet TEXT, added_by TEXT, origin TEXT, text_hash TEXT, vec BLOB
);
"""
COLUMNS = ["name", "kind", "source", "url", "domains", "platforms", "pricing", "price", "duplicate_of",
           "part_of", "part_of_name", "part_of_kind", "stars", "access", "snippet", "added_by", "origin"]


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


def files_digest(repo: Repo) -> str:
    """A fingerprint of ingredients/ from file names, sizes and times - no file is read."""
    h = hashlib.sha256()
    for path in store.files(repo):
        st = path.stat()
        h.update(f"{path.relative_to(repo.root).as_posix()}|{st.st_size}|{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def open_index(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path))
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    row = db.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
    if not row or row[0] != SCHEMA_VERSION:
        # older layout: rows are rebuilt (vectors come back from the embedding cache)
        db.execute("DROP TABLE IF EXISTS items")
        db.execute("DELETE FROM meta")
        db.execute("INSERT INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
    db.executescript(SCHEMA)
    return db


def _vectors(blobs: list[bytes]) -> np.ndarray:
    """All vectors in one matrix, without a Python loop over rows."""
    if not blobs:
        return np.zeros((0, 0), np.float32)
    flat = np.frombuffer(b"".join(blobs), dtype=np.float32)
    return flat.reshape(len(blobs), -1)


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
    names = {r["id"]: (r.get("name"), r.get("kind")) for r in recs}
    from . import sources as src_mod
    access = {sid: s.get("access", "") for sid, s in src_mod.load_all(repo).items()}
    new_rows, updates = [], []
    for r in recs:
        iid = r["id"]
        desc = (r.get("summary") or r.get("description") or "")
        whole = names.get(r.get("part_of") or "", (None, None))
        fields = (r.get("name"), r.get("kind"), r.get("source"), r.get("url"), _bar(r.get("domains")),
                  _bar(r.get("platforms")), r.get("pricing") or "", r.get("price") or "", r.get("duplicate_of") or "",
                  r.get("part_of") or "", whole[0] or "", whole[1] or "",
                  int((r.get("popularity") or {}).get("stars") or 0), access.get(r.get("source"), ""), desc[:snip],
                  r.get("added_by") or "", r.get("origin") or "")
        if iid in vecs:
            new_rows.append((iid, *fields, hashes[iid], vecs[iid].astype(np.float32).tobytes()))
        else:
            updates.append((*fields, iid))
    db.executemany(f"INSERT OR REPLACE INTO items VALUES ({','.join('?' * (len(COLUMNS) + 3))})", new_rows)
    db.executemany("UPDATE items SET " + ", ".join(f"{c}=?" for c in COLUMNS) + " WHERE id=?", updates)
    db.execute("INSERT OR REPLACE INTO meta VALUES ('model', ?)", (embedder.model,))
    db.execute("INSERT OR REPLACE INTO meta VALUES ('files', ?)", (files_digest(repo),))
    db.commit()
    db.close()
    return {"records": len(texts), "embedded": len(todo), "removed": len(stale),
            "seconds": round(time.perf_counter() - t0, 1), "model": embedder.model}


def find(repo: Repo, query: str, *, kind=None, domain=None, platform=None, pricing=None,
         top: int | None = None, copies: bool = False, min_stars: int | None = None,
         embedder=None) -> tuple[list[dict], list[str]]:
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
        stored = db.execute("SELECT value FROM meta WHERE key = 'files'").fetchone()
        if not stored or stored[0] != files_digest(repo):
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
        if min_stars:
            where.append("stars >= ?")
            args.append(int(min_stars))
        sql = "SELECT id, " + ", ".join(COLUMNS) + ", vec FROM items"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = db.execute(sql, args).fetchall()
    finally:
        db.close()
    if not rows:
        return [], warnings
    qv = embedder.embed([query_text(repo, query)])[0]
    scores = _vectors([r[-1] for r in rows]) @ qv
    n = min(top or repo.limit("default_top"), len(rows))
    order = np.argpartition(-scores, n - 1)[:n] if n < len(rows) else np.arange(len(rows))
    order = order[np.argsort(-scores[order])]
    out = []
    for i in order:
        r = dict(zip(["id", *COLUMNS], rows[int(i)][:-1]))
        r["score"] = round(float(scores[i]), 4)
        r["domains"] = [d for d in (r["domains"] or "").split("|") if d]
        r["platforms"] = [p for p in (r["platforms"] or "").split("|") if p]
        for key in ("pricing", "price", "duplicate_of", "part_of", "part_of_name", "part_of_kind", "access",
                    "added_by", "origin"):
            r[key] = r[key] or None
        out.append(r)
    return out, warnings
