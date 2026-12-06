"""The search log (`searches/YYYY-MM.jsonl`): one line per query actually run."""
from __future__ import annotations

import re
from pathlib import Path

import json

from .core import (DATE_RE, RegistryError, Repo, append_jsonl, check_source_id, normalise_source_id,
                   read_jsonl, today)

FIELDS = ["on", "engine", "query", "purpose", "reviewed", "new_sources", "known_sources", "by", "note"]
STOPWORDS = {"a", "an", "and", "the", "for", "of", "to", "in", "on", "with", "or", "by", "site",
             "i", "w", "z", "na", "do", "dla", "o", "oraz", "lub", "się"}


def check(entry: dict) -> list[str]:
    errs = []
    if not DATE_RE.match(str(entry.get("on", ""))):
        errs.append("on must be YYYY-MM-DD")
    for key in ("engine", "query", "purpose", "by"):
        if not entry.get(key):
            errs.append(f"missing {key}")
    if not isinstance(entry.get("reviewed", 0), int):
        errs.append("reviewed must be an integer")
    for key in ("new_sources", "known_sources"):
        val = entry.get(key, [])
        if not isinstance(val, list):
            errs.append(f"{key} must be a list")
            continue
        for sid in val:
            try:
                check_source_id(sid)
            except RegistryError as exc:
                errs.append(f"{key}: {exc}")
    unknown = set(entry) - set(FIELDS)
    if unknown:
        errs.append("unknown fields: " + ", ".join(sorted(unknown)))
    return errs


def normalise(entry: dict) -> dict:
    out = {"on": entry.get("on") or today(), "engine": entry.get("engine", ""),
           "query": entry.get("query", ""), "purpose": entry.get("purpose", ""),
           "reviewed": int(entry.get("reviewed") or 0),
           "new_sources": [normalise_source_id(v) for v in entry.get("new_sources") or []],
           "known_sources": [normalise_source_id(v) for v in entry.get("known_sources") or []],
           "by": entry.get("by", ""), "note": entry.get("note", "")}
    extra = {k: v for k, v in entry.items() if k not in out}
    out.update(extra)
    return out


def log_file(repo: Repo, on: str) -> Path:
    return repo.path("searches") / f"{on[:7]}.jsonl"


def _key(entry: dict) -> str:
    """Two log lines are the same when every field is (dates, words and lists alike)."""
    return json.dumps({k: v for k, v in entry.items() if not k.startswith("_")}, sort_keys=True, ensure_ascii=False)


def add(repo: Repo, entry: dict, existing: set | None = None) -> dict | None:
    """Append one entry; returns None when the same line is already in the log."""
    if not isinstance(entry, dict):
        raise RegistryError("search-log entry rejected: not an object")
    entry = normalise(entry)
    errs = check(entry)
    if errs:
        raise RegistryError("search-log entry rejected: " + "; ".join(errs))
    if existing is None:
        existing = {_key(r) for r in read_jsonl(log_file(repo, entry["on"]))}
    key = _key(entry)
    if key in existing:
        return None
    existing.add(key)
    append_jsonl(log_file(repo, entry["on"]), entry)
    return entry


def import_file(repo: Repo, path: Path) -> tuple[int, list[str], int]:
    """Returns (added, problems, already present). A bad line is reported and skipped."""
    added, problems, present = 0, [], 0
    existing = {_key({k: v for k, v in r.items() if k != "_file"}) for r in load_all(repo)}
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if add(repo, row, existing) is None:
                    present += 1
                else:
                    added += 1
            except (RegistryError, json.JSONDecodeError, ValueError, TypeError) as exc:
                problems.append(f"line {n}: {exc}")
    return added, problems, present


def load_all(repo: Repo) -> list[dict]:
    base = repo.path("searches")
    rows: list[dict] = []
    if base.exists():
        for path in sorted(base.glob("*.jsonl")):
            for row in read_jsonl(path):
                row["_file"] = path
                rows.append(row)
    return rows


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[\w.+-]+", text.lower()) if w not in STOPWORDS and len(w) > 1}


def seen(repo: Repo, query: str, threshold: float | None = None) -> list[tuple[float, dict]]:
    """Earlier queries sharing enough words with `query` (overlap coefficient)."""
    if threshold is None:
        threshold = float(repo.config.get("search_log", {}).get("seen_threshold", 0.5))
    want = words(query)
    if not want:
        return []
    hits = []
    for row in load_all(repo):
        have = words(row.get("query", ""))
        if not have:
            continue
        score = len(want & have) / min(len(want), len(have))
        if score >= threshold:
            hits.append((round(score, 2), row))
    hits.sort(key=lambda h: (-h[0], h[1].get("on", "")))
    return hits
