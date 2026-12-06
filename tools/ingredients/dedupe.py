"""Copies: the same main file republished in several places is detected by content_hash."""
from __future__ import annotations

from . import store
from .core import Repo


def original_key(rec: dict, upstream: set[str]):
    """Sort key: the upstream (vendor) copy first, then most stars, earliest harvest, id."""
    stars = int((rec.get("popularity") or {}).get("stars") or 0)
    return (0 if rec.get("source") in upstream else 1, -stars, rec.get("harvested", ""), rec["id"])


def dedupe(repo: Repo, upstream: set[str] | None = None) -> dict:
    """Set duplicate_of on copies and clear it on originals. `upstream`: source ids of type vendor."""
    if upstream is None:
        from . import sources
        upstream = {sid for sid, r in sources.load_all(repo).items() if r.get("type") == "vendor"}
    recs = store.load_all(repo)
    groups: dict[str, list[dict]] = {}
    for r in recs:
        if store.live(r) and r.get("content_hash"):
            groups.setdefault(f"{r['kind']}:{r['content_hash']}", []).append(r)
    target: dict[str, str | None] = {r["id"]: None for r in recs}
    copies = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: original_key(r, upstream))
        for r in members[1:]:
            target[r["id"]] = members[0]["id"]
            copies += 1
    # a seed (listed by an aggregator) whose origin has since been harvested is a copy of that record
    from .webharvest import Matcher
    aliases = {a: sid for sid, r in _sources(repo).items() for a in (r.get("aliases") or [])}
    matcher = Matcher(recs, lambda s: aliases.get(s, s))
    seeds = 0
    for r in recs:
        if r.get("added_by") == "aggregator" and store.live(r) and r.get("origin"):
            hit = matcher.find(r["origin"], r["kind"], r["name"], [r["id"].rstrip("/").rsplit("/", 1)[-1]])
            if hit and hit != r["id"]:
                target[r["id"]] = hit
                seeds += 1
    by_file: dict = {}
    changed_files = set()
    for r in recs:
        by_file.setdefault(r["_file"], []).append(r)
        want = target[r["id"]]
        if (r.get("duplicate_of") or None) != want:
            if want:
                r["duplicate_of"] = want
            else:
                r.pop("duplicate_of", None)
            changed_files.add(r["_file"])
    for path in changed_files:
        store.write_source(repo, store.source_of_file(repo, path), by_file[path])
    return {"groups": sum(1 for m in groups.values() if len(m) > 1), "copies": copies, "seeds": seeds,
            "files_changed": len(changed_files)}


def _sources(repo: Repo) -> dict:
    from . import sources
    return sources.load_all(repo)
