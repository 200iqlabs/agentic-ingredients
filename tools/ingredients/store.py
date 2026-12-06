"""Ingredient records (`ingredients/**.jsonl`): one JSON object per line, sorted by id.

Two groups of fields: auto ones are rewritten by every harvest, curated ones are written by
`ingredient set` / `ingredient import` and survive a re-harvest (docs/contract.md).
"""
from __future__ import annotations

import re
from pathlib import Path

from .core import (DATE_RE, RegistryError, Repo, check_source_id, ingredients_file, read_jsonl,
                   source_id_from_file, split_ingredient_id, today, write_jsonl)

FIELD_ORDER = ["id", "name", "kind", "kind_by", "description", "summary", "source", "origin", "url", "path",
               "ref", "content_hash", "duplicate_of", "platforms", "part_of", "contains", "author",
               "license", "popularity", "pricing", "price", "requires", "seen_in", "domains",
               "domains_by", "tags", "review", "added_by", "removed", "harvested"]
# Written only by people and agents through the CLI; a harvest never touches them.
CURATED = ["summary", "tags", "review"]
# Auto, but a curated value wins / extends (see merge_curated).
MIXED = ["kind", "kind_by", "domains", "domains_by", "pricing", "price", "requires", "platforms"]
REVIEW_FIELDS = ["status", "note", "by", "on"]


def canonical(rec: dict) -> dict:
    out = {k: rec[k] for k in FIELD_ORDER if k in rec and rec[k] not in (None, "", [], {})}
    out.update({k: v for k, v in rec.items() if k not in out and not k.startswith("_")
                and v not in (None, "", [], {})})
    return out


def load_source(repo: Repo, sid: str) -> list[dict]:
    return read_jsonl(ingredients_file(repo, sid))


def write_source(repo: Repo, sid: str, records: list[dict]) -> Path:
    path = ingredients_file(repo, sid)
    rows = sorted((canonical(r) for r in records), key=lambda r: r["id"])
    write_jsonl(path, rows)
    return path


def load_all(repo: Repo) -> list[dict]:
    """Every record, with `_file` and `_line` for error messages."""
    base = repo.path("ingredients")
    out: list[dict] = []
    if not base.exists():
        return out
    for path in sorted(base.rglob("*.jsonl")):
        for n, rec in enumerate(read_jsonl(path), 1):
            rec["_file"], rec["_line"] = path, n
            out.append(rec)
    return out


def files(repo: Repo) -> list[Path]:
    base = repo.path("ingredients")
    return sorted(base.rglob("*.jsonl")) if base.exists() else []


def live(rec: dict) -> bool:
    return not rec.get("removed")


def check(repo: Repo, rec: dict) -> list[str]:
    errs: list[str] = []
    iid = rec.get("id", "")
    try:
        sid, path = split_ingredient_id(iid)
    except RegistryError as exc:
        return [str(exc)]
    for key in ("name", "kind", "source", "url", "harvested"):
        if not rec.get(key):
            errs.append(f"missing {key}")
    if not rec.get("description") and not rec.get("summary"):
        errs.append("needs description or summary")
    if rec.get("source") and rec["source"] != sid:
        errs.append(f"source {rec['source']} differs from the id's source {sid}")
    if rec.get("path") and path != "/" and rec["path"] != path:
        errs.append(f"path {rec['path']} differs from the id's path {path}")
    if rec.get("kind") and rec["kind"] not in repo.vocab("kinds"):
        errs.append(f"kind {rec['kind']!r} not in taxonomy")
    if rec.get("kind_by") not in (None, "auto", "curated"):
        errs.append("kind_by must be auto or curated")
    doms = rec.get("domains") or []
    if not isinstance(doms, list) or len(doms) > repo.limit("max_domains"):
        errs.append(f"domains must be a list of at most {repo.limit('max_domains')}")
    else:
        for d in doms:
            if d not in repo.vocab("domains"):
                errs.append(f"domain {d!r} not in taxonomy")
    if rec.get("domains_by") not in (None, "auto", "curated"):
        errs.append("domains_by must be auto or curated")
    tags = rec.get("tags") or []
    if not isinstance(tags, list) or len(tags) > repo.limit("max_tags"):
        errs.append(f"tags must be a list of at most {repo.limit('max_tags')}")
    else:
        for t in tags:
            if not isinstance(t, str) or t != t.lower() or not t.strip():
                errs.append(f"tag {t!r} must be lower-case text")
    for p in rec.get("platforms") or []:
        if p not in repo.vocab("platforms"):
            errs.append(f"platform {p!r} not in taxonomy")
    if rec.get("pricing") and rec["pricing"] not in repo.vocab("pricing"):
        errs.append(f"pricing {rec['pricing']!r} not allowed")
    for k in (rec.get("contains") or {}):
        if k not in repo.vocab("kinds"):
            errs.append(f"contains key {k!r} not a kind")
    rev = rec.get("review")
    if rev is not None:
        if not isinstance(rev, dict) or rev.get("status") not in repo.vocab("review_statuses"):
            errs.append("review.status must be one of " + ", ".join(repo.vocab("review_statuses")))
    pop = rec.get("popularity")
    if pop is not None and (not isinstance(pop, dict) or not DATE_RE.match(str(pop.get("as_of", "")))):
        errs.append("popularity needs as_of")
    if len(rec.get("description") or "") > repo.limit("description_chars"):
        errs.append("description longer than the limit")
    for key in ("part_of", "duplicate_of"):
        if rec.get(key):
            try:
                split_ingredient_id(rec[key])
            except RegistryError as exc:
                errs.append(f"{key}: {exc}")
    for s in rec.get("seen_in") or []:
        try:
            check_source_id(s)
        except RegistryError as exc:
            errs.append(f"seen_in: {exc}")
    if rec.get("added_by") not in (None, "harvest", "import", "lead", "aggregator"):
        errs.append("added_by must be harvest, import, lead or aggregator")
    origin = rec.get("origin")
    if origin is not None:
        if rec.get("added_by") != "aggregator":
            errs.append("origin is written only on seeds (added_by: aggregator)")
        elif not isinstance(origin, str) or not re.match(r"^gh:[a-z0-9_.-]+/[a-z0-9_.-]+(#.+)?$", origin):
            errs.append(f"origin {origin!r} must be gh:<owner>/<repo>[#<path>]")
    elif rec.get("added_by") == "aggregator" and not sid.startswith("web:"):
        errs.append("a seed (added_by: aggregator) lives in a web source's file")
    return errs


def merge_curated(new: dict, old: dict | None) -> dict:
    """Carry curated values from the previous record into a freshly harvested one."""
    if not old:
        return new
    for key in CURATED:
        if key in old:
            new[key] = old[key]
    if old.get("kind_by") == "curated":
        new["kind"], new["kind_by"] = old["kind"], "curated"
    if old.get("domains_by") == "curated" or (
            old.get("domains_by") == "auto" and old.get("content_hash") == new.get("content_hash")
            and old.get("description") == new.get("description")):
        if old.get("domains"):
            new["domains"], new["domains_by"] = old["domains"], old.get("domains_by", "curated")
    for key in ("pricing", "price"):
        if old.get(key) and not new.get(key):
            new[key] = old[key]
    for key in ("requires", "platforms"):
        merged = list(new.get(key) or [])
        merged += [v for v in old.get(key) or [] if v not in merged]
        if merged:
            new[key] = merged
    if old.get("duplicate_of") and old.get("content_hash") == new.get("content_hash"):
        new["duplicate_of"] = old["duplicate_of"]
    # what aggregators said about the item (web adapters) outlives a re-harvest of its origin
    if old.get("seen_in"):
        new["seen_in"] = sorted(set(new.get("seen_in") or []) | set(old["seen_in"]))
    old_pop = old.get("popularity") or {}
    if old_pop.get("installs") is not None and (new.get("popularity") or {}).get("installs") is None:
        pop = dict(new.get("popularity") or {"as_of": old_pop.get("as_of")})
        pop["installs"] = old_pop["installs"]
        if old_pop.get("installs_from"):
            pop["installs_from"] = old_pop["installs_from"]
        new["popularity"] = pop
    return new


def find_record(repo: Repo, iid: str) -> tuple[str, list[dict], int]:
    sid, _ = split_ingredient_id(iid)
    recs = load_source(repo, sid)
    for n, rec in enumerate(recs):
        if rec["id"] == iid:
            return sid, recs, n
    raise RegistryError(f"no ingredient {iid}")


def set_curated(repo: Repo, iid: str, *, summary=None, domains=None, tags=None, review=None,
                kind=None, platforms=None, pricing=None, price=None, requires=None) -> dict:
    sid, recs, n = find_record(repo, iid)
    rec = recs[n]
    if summary is not None:
        rec["summary"] = summary.strip()
    if domains is not None:
        rec["domains"], rec["domains_by"] = domains, "curated"
        if not domains:
            rec.pop("domains_by", None)
    if tags is not None:
        rec["tags"] = [t.strip().lower() for t in tags if t.strip()]
    if review is not None:
        rec["review"] = review
    if kind is not None:
        rec["kind"], rec["kind_by"] = kind, "curated"
    if platforms is not None:
        rec["platforms"] = list(dict.fromkeys((rec.get("platforms") or []) + platforms))
    if pricing is not None:
        rec["pricing"] = pricing
    if price is not None:
        rec["price"] = price
    if requires is not None:
        rec["requires"] = list(dict.fromkeys((rec.get("requires") or []) + requires))
    errs = check(repo, rec)
    if errs:
        raise RegistryError(f"{iid}: " + "; ".join(errs))
    write_source(repo, sid, recs)
    return rec


def import_file(repo: Repo, path: Path, source_exists) -> list[tuple[str, str, list[str]]]:
    """Curated fields for existing records; whole records for web-only and `#/` items.

    `source_exists(sid)` says whether the origin has a source record.
    """
    results = []
    by_source: dict[str, list[dict]] = {}
    for n, row in enumerate(read_jsonl(path), 1):
        iid = row.get("id")
        try:
            sid, ipath = split_ingredient_id(iid or "")
        except RegistryError as exc:
            results.append((iid or f"line {n}", "rejected", [str(exc)]))
            continue
        if not source_exists(sid):
            results.append((iid, "rejected", [f"no source record {sid} - add it first (source add)"]))
            continue
        recs = by_source.setdefault(sid, load_source(repo, sid))
        current = next((r for r in recs if r["id"] == iid), None)
        if current is None:
            rec = dict(row)
            rec.setdefault("source", sid)
            rec.setdefault("added_by", "import")
            rec.setdefault("harvested", today())
            if ipath != "/" and sid.startswith("gh:"):
                rec.setdefault("path", ipath)
            if rec.get("domains"):
                rec.setdefault("domains_by", "curated")
            if rec.get("kind"):
                rec.setdefault("kind_by", "curated")
            errs = check(repo, rec)
            if errs:
                results.append((iid, "rejected", errs))
                continue
            recs.append(rec)
            results.append((iid, "added", []))
            continue
        updated = dict(current)
        editable = CURATED + MIXED if current.get("added_by") != "import" else list(row)
        for key, val in row.items():
            if key == "id" or key not in editable:
                continue
            updated[key] = val
        if "domains" in row and current.get("added_by") != "import":
            updated["domains_by"] = "curated"
        if "kind" in row and current.get("added_by") != "import":
            updated["kind_by"] = "curated"
        errs = check(repo, updated)
        if errs:
            results.append((iid, "rejected", errs))
            continue
        recs[recs.index(current)] = updated
        ignored = [k for k in row if k != "id" and k not in editable]
        results.append((iid, "updated", [f"ignored auto fields: {', '.join(ignored)}"] if ignored else []))
    for sid, recs in by_source.items():
        write_source(repo, sid, recs)
    return results


def source_of_file(repo: Repo, path: Path) -> str:
    return source_id_from_file(repo, path)
