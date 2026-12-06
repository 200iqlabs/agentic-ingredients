"""Source records (`sources/**.yaml`): one YAML file per place we know of."""
from __future__ import annotations

from pathlib import Path

from .core import (DATE_RE, RegistryError, Repo, check_source_id, dump_yaml, load_yaml,
                   normalise_source_id, source_file, source_id_from_url, today, write_text)

FIELD_ORDER = ["id", "name", "url", "type", "description", "kinds", "platforms", "access", "size",
               "popularity", "license", "status", "status_note", "priority", "discovered",
               "harvest_hint", "harvest_rules", "aliases", "leads_to", "scans", "notes"]
REQUIRED = ["id", "name", "url", "type", "description", "kinds", "access", "status", "status_note",
            "discovered"]
NOTE_REQUIRED = {"skipped", "out-of-scope", "dead", "partial"}
SCAN_FIELDS = ["on", "method", "coverage", "found", "listed", "new", "matched", "ref", "by", "note"]


def canonical(rec: dict) -> dict:
    out = {k: rec[k] for k in FIELD_ORDER if k in rec}
    out.update({k: v for k, v in rec.items() if k not in out})
    out.setdefault("status_note", "")
    return out


def load_all(repo: Repo) -> dict[str, dict]:
    out: dict[str, dict] = {}
    base = repo.path("sources")
    if not base.exists():
        return out
    for path in sorted(base.rglob("*.yaml")):
        rec = load_yaml(path) or {}
        sid = rec.get("id") or f"<no id in {path.relative_to(repo.root)}>"
        rec["_file"] = path
        out.setdefault(sid, rec)
    return out


def get(repo: Repo, sid: str) -> dict:
    check_source_id(sid)
    path = source_file(repo, sid)
    if not path.exists():
        raise RegistryError(f"no source {sid} (expected {path.relative_to(repo.root)})")
    return load_yaml(path) or {}


def exists(repo: Repo, sid: str) -> bool:
    return source_file(repo, sid).exists()


def save(repo: Repo, rec: dict) -> Path:
    rec = {k: v for k, v in rec.items() if not k.startswith("_")}
    path = source_file(repo, rec["id"])
    write_text(path, dump_yaml(canonical(rec)))
    cache = _ALIASES.get(repo.root)
    if cache is not None:
        for alias in rec.get("aliases") or []:
            cache[alias] = rec["id"]
    return path


_ALIASES: dict = {}


def resolve(repo: Repo, sid: str) -> str:
    """The current id of a source: itself, or the record that lists it in `aliases` (a renamed repository)."""
    sid = normalise_source_id(sid)
    if exists(repo, sid):
        return sid
    cache = _ALIASES.get(repo.root)
    if cache is None:
        cache = {a: i for i, r in load_all(repo).items() for a in (r.get("aliases") or [])}
        _ALIASES[repo.root] = cache
    return cache.get(sid, sid)


def check(repo: Repo, rec: dict) -> list[str]:
    """Errors of one source record against the contract (empty list: valid)."""
    errs: list[str] = []
    for key in REQUIRED:
        if key == "status_note":
            continue
        if rec.get(key) in (None, "", []):
            errs.append(f"missing {key}")
    sid = rec.get("id", "")
    try:
        check_source_id(sid)
    except RegistryError as exc:
        errs.append(str(exc))
    if rec.get("url"):
        try:
            derived = source_id_from_url(rec["url"])
            if derived != sid and not (sid.startswith(derived + "/")):
                errs.append(f"id {sid} does not match url (derives {derived})")
        except RegistryError as exc:
            errs.append(str(exc))
    vocab = {
        "type": repo.vocab("source_types"),
        "access": repo.vocab("access"),
        "status": repo.vocab("source_statuses"),
        "priority": repo.vocab("priorities"),
    }
    for key, allowed in vocab.items():
        if key in rec and rec[key] not in allowed:
            errs.append(f"{key} {rec[key]!r} not in taxonomy ({', '.join(allowed)})")
    for key, allowed in (("kinds", repo.vocab("kinds")), ("platforms", repo.vocab("platforms"))):
        val = rec.get(key)
        if val is None:
            continue
        if not isinstance(val, list):
            errs.append(f"{key} must be a list")
            continue
        for v in val:
            if v not in allowed:
                errs.append(f"{key} value {v!r} not in taxonomy")
    if rec.get("status") in NOTE_REQUIRED and not rec.get("status_note"):
        errs.append(f"status {rec['status']} needs status_note")
    disc = rec.get("discovered")
    if disc is not None:
        if not isinstance(disc, dict) or not DATE_RE.match(str(disc.get("on", ""))) or not disc.get("via"):
            errs.append("discovered needs {on: YYYY-MM-DD, via: ...}")
    pop = rec.get("popularity")
    if pop is not None and (not isinstance(pop, dict) or not DATE_RE.match(str(pop.get("as_of", "")))):
        errs.append("popularity needs as_of: YYYY-MM-DD")
    for n, scan in enumerate(rec.get("scans") or []):
        if not isinstance(scan, dict) or not DATE_RE.match(str(scan.get("on", ""))):
            errs.append(f"scans[{n}] needs on: YYYY-MM-DD")
            continue
        if scan.get("method") not in repo.vocab("scan_methods"):
            errs.append(f"scans[{n}].method {scan.get('method')!r} not allowed")
    for key in ("leads_to", "aliases"):
        for other in rec.get(key) or []:
            try:
                check_source_id(other)
            except RegistryError as exc:
                errs.append(f"{key}: {exc}")
    if "harvest_rules" in rec:
        rules = rec["harvest_rules"]
        if isinstance(rules, dict) and "adapter" in rules:
            from .adapters import ADAPTERS
            if not sid.startswith("web:"):
                errs.append("harvest_rules.adapter is for web sources (a GitHub source is cloned)")
            elif rules["adapter"] not in ADAPTERS:
                errs.append(f"harvest_rules.adapter {rules['adapter']!r} unknown (known: {', '.join(sorted(ADAPTERS))})")
        else:
            from .layouts import check_rules
            errs += check_rules(rules, repo.vocab("platforms"))
    return errs


def build(repo: Repo, url: str, type_: str, *, slug: str | None = None, **fields) -> dict:
    sid = source_id_from_url(url, slug)
    rec: dict = {"id": sid, "url": url, "type": type_}
    for key, val in fields.items():
        if val not in (None, "", []):
            rec[key] = val
    rec.setdefault("status", "discovered")
    rec.setdefault("status_note", "")
    via = fields.get("via") or "known"
    rec.pop("via", None)
    rec.setdefault("discovered", {"on": today(), "via": via})
    return rec


def add(repo: Repo, rec: dict, merge: bool = False) -> tuple[str, dict, list[str]]:
    """Add one record. Returns (outcome, record, errors); outcome is added|merged|exists|rejected.

    The id is normalised first, and an id that is an alias of another record (a renamed
    repository) lands on that record.
    """
    rec = dict(rec)
    try:
        check_source_id(normalise_source_id(rec.get("id", "")))
    except RegistryError as exc:
        return "rejected", rec, [str(exc)]
    sid = resolve(repo, rec["id"])
    if sid != rec["id"]:
        rec["id"] = sid
        if not rec.get("id", "").startswith("web:"):
            rec.pop("url", None)
    if rec.get("leads_to"):
        rec["leads_to"] = [normalise_source_id(v) for v in rec["leads_to"]]
    if exists(repo, sid):
        current = get(repo, sid)
        if not merge:
            return "exists", current, []
        changed = False
        for key, val in rec.items():
            if key in ("discovered", "id", "scans", "status", "status_note"):
                continue
            if key not in current or current[key] in (None, "", []):
                current[key] = val
                changed = True
            elif key == "leads_to":
                extra = [v for v in val if v not in current[key]]
                if extra:
                    current[key] = current[key] + extra
                    changed = True
        new_via = (rec.get("discovered") or {}).get("via")
        if new_via:
            disc = current.setdefault("discovered", {"on": today(), "via": new_via})
            vias = [v.strip() for v in str(disc.get("via", "")).split(";") if v.strip()]
            if new_via not in vias:
                disc["via"] = "; ".join(vias + [new_via])
                changed = True
        errs = check(repo, current)
        if errs:
            return "rejected", current, errs
        if changed:
            save(repo, current)
        return "merged", current, []
    errs = check(repo, rec)
    if errs:
        return "rejected", rec, errs
    save(repo, rec)
    return "added", rec, []


def set_fields(repo: Repo, sid: str, updates: dict) -> dict:
    rec = get(repo, sid)
    for key, val in updates.items():
        if val is None:
            continue
        rec[key] = val
    errs = check(repo, rec)
    if errs:
        raise RegistryError(f"{sid}: " + "; ".join(errs))
    save(repo, rec)
    return rec


def import_file(repo: Repo, path: Path) -> list[tuple[str, str, list[str]]]:
    data = load_yaml(path)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise RegistryError(f"{path}: expected a YAML list of source records")
    results = []
    for n, item in enumerate(data):
        label = item.get("id") or item.get("url") if isinstance(item, dict) else None
        label = label or f"#{n}"
        try:
            if not isinstance(item, dict) or not item.get("url"):
                results.append((label, "rejected", ["no url"]))
                continue
            item = dict(item)
            if item.get("id"):
                item["id"] = normalise_source_id(item["id"])
            else:
                item["id"] = source_id_from_url(item["url"], item.pop("slug", None))
            item.setdefault("status", "discovered")
            item.setdefault("status_note", "")
            item.setdefault("discovered", {"on": today(), "via": "known"})
            outcome, rec, errs = add(repo, item, merge=True)
            results.append((rec.get("id", label), outcome, errs))
        except (RegistryError, ValueError, TypeError, AttributeError) as exc:
            # one bad record never stops the import: it is reported with its reason
            results.append((label, "rejected", [str(exc)]))
    return results


def last_scan(rec: dict) -> dict | None:
    scans = rec.get("scans") or []
    return scans[-1] if scans else None


def list_rows(repo: Repo, status: str | None = None, type_: str | None = None) -> list[dict]:
    rows = []
    for sid, rec in sorted(load_all(repo).items()):
        if status and rec.get("status") != status:
            continue
        if type_ and rec.get("type") != type_:
            continue
        scan = last_scan(rec) or {}
        rows.append({"id": sid, "status": rec.get("status", ""), "type": rec.get("type", ""),
                     "priority": rec.get("priority", "normal"), "last_scan": scan.get("on", ""),
                     "found": scan.get("found", ""), "name": rec.get("name", ""),
                     "note": rec.get("status_note", "")})
    return rows
