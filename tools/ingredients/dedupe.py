"""Copies: the same main file republished in several places is detected by content_hash.

Which record of a group is the original (docs/contract.md -> Copies): first the repository - a vendor
source, then the most starred, then the earliest harvested - and inside that repository the canonical
path: not under a backup folder, not in a per-tool, generated or vendored copy, not inside a plugin
folder, then the shallowest. Without the path rule a tie inside one repository fell to the id, and
`.claude/...`, `backup/...` or `plugins/<p>/skills/...` sort before `skills/...`.
"""
from __future__ import annotations

import re

from . import store
from .core import Repo
from .layouts import COPY_DIRS

# A folder that marks what lies under it as a kept-aside copy: a backup, an old or archived version.
BACKUP_RE = re.compile(r"^(backups?|bak|old|archived?|deprecated|legacy|obsolete|attic|trash|copy|copies|snapshots?)$"
                       r"|backup|\.(bak|old|orig)$|[-_ ](old|copy|bak)$", re.I)
# Folders of copies made for a tool, by a build, or taken from elsewhere (harness folders: layouts.COPY_DIRS).
GENERATED = {"dist", "build", "out", "generated", "vendor", "vendored", "third_party", "third-party", "external",
             "external-sources", "upstream", "upstreams", "node_modules"}


def path_rank(rec: dict, kind_of: dict[str, str]) -> int:
    """How much a record's place in its repository looks like a copy: 0 canonical, 1 inside a plugin
    folder, 2 a per-tool, generated or vendored copy, 3 under a backup folder. Only the folders above
    the item count - an item may itself be named `legacy-migrator`."""
    folders = [s.lower() for s in rec["id"].split("#", 1)[1].split("/")[:-1]]
    if any(BACKUP_RE.search(s) for s in folders):
        return 3
    if any(s in COPY_DIRS or s in GENERATED for s in folders):
        return 2
    if rec.get("part_of") and kind_of.get(rec["part_of"]) == "plugin":
        return 1
    return 0


def original_order(members: list[dict], upstream: set[str], kind_of: dict[str, str]):
    """Sort key for one group of copies: the repository first (vendor, most stars, earliest harvested -
    taken per repository, so its records stay together), then the canonical path inside it."""
    stars: dict[str, int] = {}
    first: dict[str, str] = {}
    for r in members:
        src = r.get("source") or ""
        stars[src] = max(stars.get(src, 0), int((r.get("popularity") or {}).get("stars") or 0))
        first[src] = min(first.get(src, "9999-99-99"), r.get("harvested", ""))

    def key(rec: dict):
        src = rec.get("source") or ""
        path = rec["id"].split("#", 1)[1]
        return (0 if src in upstream else 1, -stars[src], first[src], src,
                path_rank(rec, kind_of), path.count("/"), rec.get("harvested", ""), rec["id"])
    return key


def dedupe(repo: Repo, upstream: set[str] | None = None) -> dict:
    """Set duplicate_of on copies and clear it on originals. `upstream`: source ids of type vendor."""
    if upstream is None:
        from . import sources
        upstream = {sid for sid, r in sources.load_all(repo).items() if r.get("type") == "vendor"}
    recs = store.load_all(repo)
    kind_of = {r["id"]: r.get("kind") for r in recs}
    groups: dict[str, list[dict]] = {}
    for r in recs:
        if store.live(r) and r.get("content_hash"):
            groups.setdefault(f"{r['kind']}:{r['content_hash']}", []).append(r)
    target: dict[str, str | None] = {r["id"]: None for r in recs}
    copies = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=original_order(members, upstream, kind_of))
        for r in members[1:]:
            target[r["id"]] = members[0]["id"]
            copies += 1
    before = {r["id"]: r.get("duplicate_of") or None for r in recs}
    _apply(recs, target)  # the matcher prefers originals: it must see this run's copies, not the last run's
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
    _apply(recs, target)
    by_file: dict = {}
    changed_files = set()
    for r in recs:
        by_file.setdefault(r["_file"], []).append(r)
        if before[r["id"]] != target[r["id"]]:
            changed_files.add(r["_file"])
    for path in changed_files:
        store.write_source(repo, store.source_of_file(repo, path), by_file[path])
    return {"groups": sum(1 for m in groups.values() if len(m) > 1), "copies": copies, "seeds": seeds,
            "files_changed": len(changed_files)}


def _apply(recs: list[dict], target: dict[str, str | None]) -> None:
    for r in recs:
        if target[r["id"]]:
            r["duplicate_of"] = target[r["id"]]
        else:
            r.pop("duplicate_of", None)


def _sources(repo: Repo) -> dict:
    from . import sources
    return sources.load_all(repo)
