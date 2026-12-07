"""Harvest a web source (an aggregator, a registry, a gallery) through its adapter.

`registry.py harvest web:<domain>` reads `harvest_rules.adapter` of the source record, runs that
adapter (adapters.py) and writes what it lists (docs/contract.md -> Web sources):

- an item whose origin is already in the registry is **matched**: the aggregator goes into the
  origin record's `seen_in`, its install count into `popularity`; nothing new is written;
- an item whose origin we have not harvested becomes a **seed** in the aggregator's own file,
  `ingredients/web/<aggregator>.jsonl` (`added_by: aggregator`, `origin`), until the origin is
  harvested - then `dedupe` marks the seed as a copy of the origin record;
- an item that lives in the aggregator itself (a registry hosting its packages) is written in the
  same file as an ordinary record (`added_by: harvest`, no `origin`);
- after a complete run, at most `web.max_leads` origin repositories we do not know yet - those
  with most items and stars - become `discovered` sources; the long tail stays visible only
  through the seeds' `origin`.

Only a complete run - the whole source as its record defines it - drops records the site no longer
lists. A run of some of the adapter's sections or categories, or with a parameter set for that run
only (`--set`), is partial and drops nothing outside the part it read.

Every run appends a `scans` entry and sets the status. Nothing an adapter reads is executed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from . import sources as src_mod
from . import store
from .core import RegistryError, Repo, check_source_id, slugify, today
from .layouts import clean


@dataclass
class Item:
    """One entry an adapter read from a site."""
    key: str                      # path part of the record id: "<owner>/<repo>/<path or slug>" or a registry slug
    name: str
    description: str
    kind: str
    url: str = ""                 # the item at its origin when known, else its page on the site
    origin: str | None = None     # gh:<owner>/<repo>[#<path>] - where the item really lives
    page: str | None = None       # the item's page on the aggregator
    stars: int | None = None      # stars of the origin repository
    installs: int | None = None   # installs or downloads the site reports
    platforms: list = field(default_factory=list)
    author: str | None = None
    license: str | None = None
    hosted: bool = False          # it lives in the site itself: a record, not a seed
    pricing: str | None = None
    price: str | None = None
    views: int | None = None      # page views the site reports (n8n templates)
    alt_names: list = field(default_factory=list)  # other names to match by (a URL slug)


@dataclass
class Ctx:
    """What an adapter gets: the fetcher, its parameters, the trial limit, and where to report."""
    fetcher: object
    params: dict
    source: dict
    limit: int | None = None
    log: Callable = print
    method: str = "scrape"        # api | scrape - set by the adapter
    gaps: list = field(default_factory=list)      # what was not read and why (coverage stays partial)
    refused: list = field(default_factory=list)   # what the site refused (status, robots.txt)
    skipped: dict = field(default_factory=dict)   # reason -> count of entries not taken
    part: str | None = None       # the run read only this part of the source ("sections plugins")
    covers: Callable | None = None  # record -> True when it lies in that part; None: the adapter cannot tell

    def skip(self, reason: str, n: int = 1) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + n

    def read_part(self, part: str, covers: Callable | None = None) -> None:
        """Declare that this run reads only part of the source (some of its sections or categories).
        The run is then partial: it drops only earlier records `covers` says lie in that part - none when
        the adapter cannot tell which records those are."""
        self.part, self.covers = part, covers


# --- matching items to records that are already in the registry -------------------------

GH_ORIGIN_RE = re.compile(r"^gh:[a-z0-9_.-]+/[a-z0-9_.-]+(#.+)?$")


def norm(text: str | None) -> str:
    return slugify(text or "")


def gh_origin(owner_repo: str, path: str | None = None) -> str | None:
    """`gh:owner/repo[#path]` from parts read on a site; None when they do not look like GitHub."""
    owner_repo = (owner_repo or "").strip().strip("/")
    if owner_repo.endswith(".git"):
        owner_repo = owner_repo[:-4]
    parts = owner_repo.split("/")
    if len(parts) != 2 or not all(re.match(r"^[A-Za-z0-9_.-]+$", p) for p in parts):
        return None
    sid = f"gh:{parts[0].lower()}/{parts[1].lower()}"
    path = (path or "").strip().strip("/")
    if path.lower().endswith("/skill.md") or path.lower() == "skill.md":
        path = path[: -len("SKILL.md")].rstrip("/")
    return f"{sid}#{path}" if path else sid


def github_url_origin(url: str) -> str | None:
    """`https://github.com/o/r/(tree|blob)/<branch>/<path>` or a raw URL -> `gh:o/r#path`."""
    m = re.match(r"^https?://github\.com/([^/]+)/([^/#?]+)(?:/(?:tree|blob)/[^/]+/?(.*))?", url or "")
    if m:
        return gh_origin(f"{m.group(1)}/{m.group(2)}", (m.group(3) or "").split("?")[0].split("#")[0])
    m = re.match(r"^https?://raw\.githubusercontent\.com/([^/]+)/([^/]+)/[^/]+/(.*)$", url or "")
    if m:
        return gh_origin(f"{m.group(1)}/{m.group(2)}", m.group(3))
    return None


class Matcher:
    """Finds the registry record an aggregator's item stands for, by id, folder name or name.

    Seeds (`added_by: aggregator`) are never targets: a seed matches only real records.
    """

    def __init__(self, records: list[dict], resolve: Callable[[str], str] = lambda s: s):
        self.resolve = resolve
        self.ids: set[str] = set()
        self.by_name: dict[tuple, str] = {}
        self.by_base: dict[tuple, str] = {}
        self.whole_names: dict[str, str] = {}
        for r in sorted(records, key=lambda r: (bool(r.get("duplicate_of")), r["id"])):
            if not store.live(r) or r.get("added_by") == "aggregator":
                continue
            iid = r["id"]
            self.ids.add(iid)
            src = r.get("source") or iid.split("#", 1)[0]
            self.by_name.setdefault((src, r.get("kind"), norm(r.get("name"))), iid)
            path = iid.split("#", 1)[1]
            if path == "/":
                self.whole_names[iid] = norm(r.get("name"))
            else:
                base = path.rstrip("/").split("/")[-1].split(":")[-1]
                base = re.sub(r"\.(agent|prompt|instructions|chatmode)?\.?md$|\.toml$|\.mdc$", "", base, flags=re.I)
                self.by_base.setdefault((src, r.get("kind"), norm(base)), iid)

    def find(self, origin: str | None, kind: str, name: str, alt_names=()) -> str | None:
        if not origin or not GH_ORIGIN_RE.match(origin):
            return None
        src, _, path = origin.partition("#")
        src = self.resolve(src)
        if path:
            for cand in (f"{src}#{path}", f"{src}#{path.rstrip('/')}"):
                if cand in self.ids:
                    return cand
            base = path.rstrip("/").split("/")[-1]
            base = re.sub(r"\.(agent|prompt|instructions|chatmode)?\.?md$|\.toml$|\.mdc$", "", base, flags=re.I)
            hit = self.by_base.get((src, kind, norm(base)))
            if hit:
                return hit
        names = [norm(n) for n in (name, *alt_names) if n]
        for n in names:
            hit = self.by_name.get((src, kind, n)) or self.by_base.get((src, kind, n))
            if hit:
                return hit
        whole = f"{src}#/"
        if kind in ("plugin", "system", "team") and not path and whole in self.ids \
                and set(names) & {self.whole_names.get(whole), norm(src.split("/")[-1])}:
            return whole  # the repository is the one plugin the site lists
        return None


def build_matcher(repo: Repo) -> Matcher:
    aliases = {a: sid for sid, r in src_mod.load_all(repo).items() for a in (r.get("aliases") or [])}
    return Matcher(store.load_all(repo), lambda s: aliases.get(s, s))


# --- the run ------------------------------------------------------------------------------

def harvest_web(repo: Repo, sid: str, *, limit: int | None = None, fetcher=None, log=print,
                refresh: bool = False, overrides: dict | None = None) -> dict:
    from . import adapters
    from .web import Fetcher, Refused

    check_source_id(sid)
    rec = src_mod.get(repo, sid)
    rules = dict(rec.get("harvest_rules") or {}, **(overrides or {}))
    name = rules.get("adapter")
    if not name:
        raise RegistryError(f"{sid}: no harvest_rules.adapter - set one (adapters: {', '.join(sorted(adapters.ADAPTERS))}) "
                            "or record what was done by hand with `source scan`")
    if name not in adapters.ADAPTERS:
        raise RegistryError(f"{sid}: unknown adapter {name!r} (known: {', '.join(sorted(adapters.ADAPTERS))})")
    fetcher = fetcher or Fetcher(repo, refresh=refresh, log=log)
    params = {k: v for k, v in rules.items() if k not in ("adapter", "note")}
    ctx = Ctx(fetcher=fetcher, params=params, source=rec, limit=limit, log=log)
    day = today()
    max_chars = repo.limit("description_chars")
    kinds = set(repo.vocab("kinds"))
    platforms = set(repo.vocab("platforms"))

    items: dict[str, Item] = {}
    listed = 0
    log(f"{sid}: reading with adapter {name}" + (f" (trial, --limit {limit})" if limit else "") + " ...")
    try:
        for it in adapters.ADAPTERS[name](ctx):
            listed += 1
            it.name = clean(it.name, 200)
            it.description = clean(it.description, max_chars)
            if not it.name:
                ctx.skip("no name")
                continue
            if not it.description:
                ctx.skip("no description")
                continue
            if it.kind not in kinds:
                ctx.skip(f"kind {it.kind} not in taxonomy")
                continue
            it.key = it.key.strip("/")
            if not it.key:
                ctx.skip("no key")
                continue
            it.platforms = [p for p in dict.fromkeys(it.platforms) if p in platforms]
            prev = items.get(it.key)
            if prev is None or (it.stars or 0) > (prev.stars or 0):
                items[it.key] = it
            if limit and len(items) >= limit:
                ctx.gaps.append(f"trial run: stopped after {limit} items (--limit)")
                break
    except Refused as exc:
        ctx.refused.append(f"{exc.url}: {exc.reason}")
        log(f"{sid}: refused - {exc.reason} ({exc.url}); keeping what was read")

    matcher = build_matcher(repo)
    matched: dict[str, Item] = {}
    seeds: list[dict] = []
    hosted = 0
    for key, it in sorted(items.items()):
        target = None if it.hosted else matcher.find(it.origin, it.kind, it.name, it.alt_names)
        if target and not target.startswith(sid + "#"):
            matched[target] = it
            continue
        pop = {k: v for k, v in (("stars", it.stars), ("installs", it.installs), ("views", it.views))
               if v is not None}
        r = {"id": f"{sid}#{key}", "name": it.name, "kind": it.kind, "description": it.description,
             "source": sid, "url": it.url or it.page or rec.get("url"), "platforms": it.platforms or None,
             "author": it.author, "license": it.license,
             "popularity": dict(pop, as_of=day) if pop else None,
             "pricing": it.pricing, "price": it.price,
             "added_by": "harvest" if it.hosted else "aggregator", "harvested": day}
        if not it.hosted:
            r["origin"] = it.origin
        else:
            hosted += 1
        seeds.append(r)

    # Complete = the whole source as its record defines it. A run of only some sections or categories, or
    # with a parameter set for this run only (`--set`), is partial: it drops only what the adapter says lies
    # in the part it read (a section's own kind), never a record outside it.
    uncut = not (limit or ctx.gaps or ctx.refused)
    complete = uncut and ctx.part is None and not overrides
    covers = ctx.covers if uncut and ctx.part is not None else None
    written, dropped, removed = _write_own(repo, sid, seeds, complete, day, covers)
    annotated = _annotate(repo, sid, matched, day)
    leads = _leads(repo, sid, list(items.values()), day) if complete or ctx.params.get("leads_when_partial") else []

    n_seeds = len(seeds) - hosted
    parts = [f"{listed} listed", f"{len(items)} taken"]
    if hosted:
        parts.append(f"{hosted} items hosted by the site")
    parts += [f"{n_seeds} seeds (origin not harvested)", f"{len(matched)} matched to harvested ingredients"]
    if leads:
        parts.append(f"{len(leads)} origin repositories added as discovered sources")
    for reason, n in sorted(ctx.skipped.items()):
        parts.append(f"{n} skipped: {reason}")
    if ctx.refused:
        parts.append("refused: " + "; ".join(ctx.refused[:3]))
    if ctx.gaps:
        parts.append("not read: " + "; ".join(dict.fromkeys(ctx.gaps)))
    narrowed = []
    if ctx.part:
        narrowed.append(f"read only {ctx.part}" + ("" if covers else ", nothing dropped"))
    if overrides:
        narrowed.append("parameters for this run only: " + ", ".join(f"{k}={v}" for k, v in overrides.items()))
    parts += narrowed
    rec = src_mod.get(repo, sid)
    coverage = "full" if complete else ("sample" if limit else "partial")
    rec.setdefault("scans", []).append({
        "on": day, "method": ctx.method, "coverage": coverage, "found": len(seeds), "listed": listed,
        "new": written, "matched": len(matched), "by": f"registry.py harvest ({name})", "note": ", ".join(parts)})
    if not complete:
        why = ctx.refused[:1] + list(dict.fromkeys(ctx.gaps))[:2] + [f"the run of {day} {n}" for n in narrowed[:1]]
        rec["status"], rec["status_note"] = "partial", clean("; ".join(why), 300)
    elif seeds:
        rec["status"], rec["status_note"] = "harvested", ""
    elif matched or leads:
        rec["status"], rec["status_note"] = "mined", ""
    else:
        rec["status"], rec["status_note"] = "partial", "the adapter found nothing usable"
    if leads:
        rec["leads_to"] = sorted(set((rec.get("leads_to") or []) + leads))
    src_mod.save(repo, rec)
    return {"source": sid, "adapter": name, "listed": listed, "taken": len(items), "seeds": n_seeds,
            "hosted": hosted, "new": written, "matched": len(matched), "annotated": annotated,
            "leads": len(leads), "dropped": dropped, "removed_kept": removed, "skipped": ctx.skipped,
            "refused": ctx.refused, "gaps": list(dict.fromkeys(ctx.gaps)), "status": rec["status"],
            "requests": getattr(fetcher, "requests", 0), "cache_hits": getattr(fetcher, "cache_hits", 0),
            "complete": complete, "part": ctx.part, "overrides": dict(overrides or {})}


def _write_own(repo: Repo, sid: str, fresh: list[dict], complete: bool, day: str,
               covers: Callable | None = None) -> tuple[int, int, int]:
    """Seeds and hosted items into the aggregator's own file; curated fields survive.

    A complete run drops what the site no longer lists (curated ones are kept, marked removed); a run
    of part of the source drops only records `covers` places in that part; a trial or other partial run
    only adds and refreshes. Records written by `ingredient import` (paid kits found by hand) are
    never touched.
    """
    old = {r["id"]: r for r in store.load_source(repo, sid)}
    out: dict[str, dict] = {}
    new = 0
    for r in fresh:
        prev = old.get(r["id"])
        if prev is not None and prev.get("added_by") == "import":
            continue
        if prev is None:
            new += 1
        out[r["id"]] = store.merge_curated(r, prev)
    dropped = removed = 0
    for iid, o in old.items():
        if iid in out:
            continue
        if o.get("added_by") == "import" or not (complete or (covers is not None and covers(o))):
            out[iid] = o
        elif any(k in o for k in store.CURATED) or o.get("domains_by") == "curated":
            o["removed"] = o.get("removed") or day
            out[iid] = o
            removed += 1
        else:
            dropped += 1
    if out or old:
        store.write_source(repo, sid, list(out.values()))
    return new, dropped, removed


def _annotate(repo: Repo, sid: str, matched: dict[str, Item], day: str) -> int:
    """Matched origin records get the aggregator in `seen_in` and its install count."""
    by_source: dict[str, list[str]] = {}
    for iid in matched:
        by_source.setdefault(iid.split("#", 1)[0], []).append(iid)
    changed = 0
    for osid, ids in by_source.items():
        recs = store.load_source(repo, osid)
        want = set(ids)
        dirty = False
        for r in recs:
            if r["id"] not in want:
                continue
            it = matched[r["id"]]
            seen = sorted(set((r.get("seen_in") or []) + [sid]))
            pop = dict(r.get("popularity") or {})
            before = (r.get("seen_in"), dict(pop))
            if it.installs is not None and it.installs > int(pop.get("installs") or 0):
                pop["installs"], pop["installs_from"] = it.installs, sid
            if it.stars is not None and pop.get("stars") is None:
                pop["stars"] = it.stars
            if pop and pop != before[1]:
                pop["as_of"] = day
            r["seen_in"] = seen
            if pop:
                r["popularity"] = pop
            if (r.get("seen_in"), r.get("popularity") or {}) != before:
                dirty = True
                changed += 1
        if dirty:
            store.write_source(repo, osid, recs)
    return changed


def _leads(repo: Repo, sid: str, items: list[Item], day: str) -> list[str]:
    """At most `web.max_leads` origin repositories we have no record of become `discovered`."""
    cap = int((repo.config.get("web") or {}).get("max_leads", 200))
    known = src_mod.load_all(repo)
    aliases = {a for r in known.values() for a in (r.get("aliases") or [])}
    groups: dict[str, dict] = {}
    for it in items:
        if it.hosted or not it.origin or not GH_ORIGIN_RE.match(it.origin):
            continue
        osid = it.origin.split("#", 1)[0]
        if osid in known or osid in aliases or osid == sid:
            continue
        g = groups.setdefault(osid, {"n": 0, "stars": 0, "kinds": set(), "names": []})
        g["n"] += 1
        g["stars"] = max(g["stars"], it.stars or 0)
        g["kinds"].add(it.kind)
        if len(g["names"]) < 3:
            g["names"].append(it.name)
    ranked = sorted(groups.items(), key=lambda kv: (-kv[1]["n"], -kv[1]["stars"], kv[0]))[:cap]
    added = []
    for rank, (osid, g) in enumerate(ranked):
        prio = "high" if rank < cap // 4 else ("normal" if rank < cap // 2 else "low")
        what = ", ".join(sorted(g["kinds"]))
        rec = src_mod.build(repo, f"https://github.com/{osid[3:]}", "collection", name=osid[3:],
                            description=clean(f"Repository listed by {sid} with {g['n']} item(s) ({what}), "
                                              f"e.g. {', '.join(g['names'])}.", 400),
                            kinds=sorted(g["kinds"]), access="free", priority=prio, via=sid,
                            popularity={"stars": g["stars"], "as_of": day} if g["stars"] else None,
                            harvest_hint=f"git clone; seeds from {sid} point here (ingredients/web/ file of {sid}, field origin)")
        outcome, saved, _ = src_mod.add(repo, rec)
        if outcome == "added":
            added.append(saved["id"])
    return added


def record_manual_scan(repo: Repo, sid: str, *, coverage: str, note: str, status: str | None = None,
                       status_note: str | None = None, method: str = "manual", by: str = "") -> dict:
    """A scan done by hand (a shop page, a kit already imported): the ledger knows we looked."""
    rec = src_mod.get(repo, sid)
    found = len([r for r in store.load_source(repo, sid) if store.live(r)])
    rec.setdefault("scans", []).append({"on": today(), "method": method, "coverage": coverage, "found": found,
                                        "by": by or "registry.py source scan", "note": note})
    if status:
        rec["status"] = status
        rec["status_note"] = status_note or ""
    errs = src_mod.check(repo, rec)
    if errs:
        raise RegistryError(f"{sid}: " + "; ".join(errs))
    src_mod.save(repo, rec)
    return rec
