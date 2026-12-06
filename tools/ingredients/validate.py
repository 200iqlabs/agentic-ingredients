"""`registry.py validate`: schema, vocabularies, unique ids, references resolve, views current."""
from __future__ import annotations

from . import searchlog, sources, store, views
from .core import RegistryError, Repo, source_file, source_id_from_file


def validate(repo: Repo, check_views: bool = True) -> list[str]:
    errs: list[str] = []

    rels: dict = {}

    def rel(p):
        # one relative path per file, not per record (relative_to costs ~0.1 ms, x records x2)
        r = rels.get(p)
        if r is None:
            r = rels[p] = p.relative_to(repo.root).as_posix()
        return r

    # taxonomy shape
    for name in ("kinds", "domains", "platforms", "source_types", "source_statuses"):
        if not isinstance(repo.taxonomy.get(name), dict) or not repo.taxonomy[name]:
            errs.append(f"taxonomy.yaml: {name} must be a mapping of value -> definition")
    for dom, spec in (repo.taxonomy.get("domains") or {}).items():
        if not isinstance(spec, dict) or not spec.get("definition"):
            errs.append(f"taxonomy.yaml: domain {dom} needs a definition")

    # sources
    srcs = sources.load_all(repo)
    for sid, rec in srcs.items():
        path = rec["_file"]
        clean = {k: v for k, v in rec.items() if not k.startswith("_")}
        for e in sources.check(repo, clean):
            errs.append(f"{rel(path)}: {e}")
        try:
            if source_id_from_file(repo, path) != rec.get("id"):
                errs.append(f"{rel(path)}: id {rec.get('id')} does not match the file's place "
                            f"(expected {rel(source_file(repo, rec['id'])) if rec.get('id') else '?'})")
        except RegistryError as exc:
            errs.append(f"{rel(path)}: {exc}")
    seen_files: dict[str, str] = {}
    for sid, rec in srcs.items():
        seen_files.setdefault(sid, rel(rec["_file"]))
        for lead in rec.get("leads_to") or []:
            if lead not in srcs:
                errs.append(f"{rel(rec['_file'])}: leads_to {lead} has no source record")

    # ingredients
    recs = store.load_all(repo)
    ids: dict[str, str] = {}
    for path in store.files(repo):
        try:
            sid = source_id_from_file(repo, path)
        except RegistryError as exc:
            errs.append(str(exc))
            continue
        if sid not in srcs:
            errs.append(f"{rel(path)}: no source record {sid}")
    prev: dict = {}
    file_sid: dict = {}
    for r in recs:
        where = f"{rel(r['_file'])}:{r['_line']}"
        clean = {k: v for k, v in r.items() if not k.startswith("_")}
        for e in store.check(repo, clean):
            errs.append(f"{where}: {e}")
        iid = r.get("id", "")
        if iid in ids:
            errs.append(f"{where}: duplicate id {iid} (first in {ids[iid]})")
        ids.setdefault(iid, where)
        if r["_file"] not in file_sid:
            try:
                file_sid[r["_file"]] = source_id_from_file(repo, r["_file"])
            except RegistryError:
                file_sid[r["_file"]] = None
        if r.get("source") and file_sid[r["_file"]] not in (None, r["source"]):
            errs.append(f"{where}: record of {r['source']} lies in another source's file")
        last = prev.get(r["_file"])
        if last is not None and iid < last:
            errs.append(f"{where}: lines are not sorted by id")
        prev[r["_file"]] = iid
    for r in recs:
        where = f"{rel(r['_file'])}:{r['_line']}"
        for key in ("part_of", "duplicate_of"):
            if r.get(key) and r[key] not in ids:
                errs.append(f"{where}: {key} {r[key]} does not resolve")
        if r.get("duplicate_of") == r.get("id"):
            errs.append(f"{where}: duplicate_of points at itself")
        for s in r.get("seen_in") or []:
            if s not in srcs:
                errs.append(f"{where}: seen_in {s} has no source record")

    # search log
    for row in searchlog.load_all(repo):
        clean = {k: v for k, v in row.items() if not k.startswith("_")}
        for e in searchlog.check(clean):
            errs.append(f"{rel(row['_file'])}: {clean.get('query', '?')!r}: {e}")
        if str(clean.get("on", ""))[:7] != row["_file"].stem:
            errs.append(f"{rel(row['_file'])}: entry of {clean.get('on')} in the wrong month file")

    if check_views:
        for p in views.stale(repo):
            errs.append(f"generated view {p} - run: tools/py tools/registry.py views")
    return errs
