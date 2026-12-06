"""Harvest a GitHub source: shallow clone, recognise ingredients by layout, write the JSONL.

Safety (docs/contract.md -> Safety): everything in a clone is untrusted. This module only
reads text files: it never executes, imports or installs anything from a clone, never runs a
process with a clone as its working directory, clones without submodules and without LFS,
skips symbolic links and files above the size limit.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

from . import sources as src_mod
from . import store
from .core import RegistryError, Repo, loads_yaml, slugify, source_id_from_url, today

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache",
             "site-packages", "dist", ".next"}
DOC_NAMES = {"readme.md", "changelog.md", "license.md", "contributing.md", "index.md",
             "claude.md", "agents.md", "security.md", "code_of_conduct.md"}
AGGREGATOR_TYPES = {"aggregator", "marketplace", "awesome-list", "registry"}


# --- reading files --------------------------------------------------------------------

def read_text(path: Path, max_bytes: int) -> str | None:
    """Text of a regular file inside the clone; None for links, big or binary files."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def content_hash(text: str | None, min_bytes: int) -> str | None:
    if text is None or len(text.encode("utf-8")) < min_bytes:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_front_matter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    m = re.match(r"^---[ \t]*\n(.*?)\n---[ \t]*(\n|$)", text, re.S)
    if not m:
        return {}, text
    raw, body = m.group(1), text[m.end():]
    try:
        data = loads_yaml(raw)
        if isinstance(data, dict):
            return data, body
    except Exception:  # malformed YAML in third-party files is common
        pass
    data = {}
    for line in raw.splitlines():
        km = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if km:
            data[km.group(1)] = km.group(2).strip().strip("'\"")
    return data, body


def first_paragraph(body: str) -> str:
    lines, in_code, started = [], False, False
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if not s:
            if started:
                break
            continue
        if s.startswith(("#", "<!--", "<", "[![", "![", "|", "---", ">")):
            if started:
                break
            continue
        started = True
        lines.append(s)
    return " ".join(lines)


def clean(text, limit: int) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def as_name(value) -> str | None:
    if isinstance(value, dict):
        value = value.get("name")
    if isinstance(value, list):
        value = ", ".join(as_name(v) or "" for v in value)
    return clean(value, 200) or None


# --- git and GitHub -------------------------------------------------------------------

def git(args: list[str], timeout: int, cwd: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1")
    return subprocess.run(["git", "-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=",
                           "-c", "filter.lfs.required=false", "-c", "core.fsmonitor=false", *args],
                          cwd=str(cwd), env=env, capture_output=True, timeout=timeout)


def clone(url: str, dest: Path, timeout: int, cwd: Path) -> tuple[str, str]:
    """Fresh shallow clone; returns (commit sha, branch name)."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    res = git(["clone", "--depth", "1", "--no-recurse-submodules", "--single-branch", "--quiet",
               url, str(dest)], timeout, cwd)
    if res.returncode != 0:
        raise RegistryError(f"git clone {url} failed: {res.stderr.decode('utf-8', 'replace').strip()}")
    gitdir = ["--git-dir", str(dest / ".git")]
    sha = git(gitdir + ["rev-parse", "HEAD"], 60, cwd).stdout.decode().strip()
    branch = git(gitdir + ["symbolic-ref", "--short", "HEAD"], 60, cwd).stdout.decode().strip()
    return sha, branch or "HEAD"


def github_meta(owner_repo: str) -> dict:
    """Stars, license and description of a GitHub repository; {} when unavailable."""
    data = None
    if shutil.which("gh"):
        try:
            res = subprocess.run(["gh", "api", f"repos/{owner_repo}"], capture_output=True, timeout=60)
            if res.returncode == 0:
                data = json.loads(res.stdout.decode("utf-8"))
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            data = None
    if data is None:
        try:
            req = urllib.request.Request(f"https://api.github.com/repos/{owner_repo}",
                                         headers={"Accept": "application/vnd.github+json",
                                                  "User-Agent": "agentic-ingredients-registry"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return {}
    lic = (data.get("license") or {}).get("spdx_id")
    return {"stars": data.get("stargazers_count"), "license": None if lic in (None, "NOASSERTION") else lic,
            "description": data.get("description"), "name": data.get("name"),
            "default_branch": data.get("default_branch")}


# --- recognising ingredients ----------------------------------------------------------

@dataclass
class Found:
    records: dict = field(default_factory=dict)       # path -> record (without id/source fields)
    leads: dict = field(default_factory=dict)          # source id -> lead info
    members: dict = field(default_factory=dict)        # item path -> plugin path (explicit lists)
    skipped_web_leads: int = 0


def _rel(root: Path, p: Path) -> str:
    return PurePosixPath(p.relative_to(root).as_posix()).as_posix()


def walk(root: Path):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS
                             and not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            yield Path(dirpath) / name


def _under(path: str, folder: str) -> bool:
    return folder == "/" or path == folder or path.startswith(folder.rstrip("/") + "/")


def scan(root: Path, limits: dict) -> Found:
    """Recognise ingredients in a checked-out tree. Paths are POSIX, relative to root."""
    max_bytes, dlim, hmin = limits["max_file_bytes"], limits["description_chars"], limits["hash_min_bytes"]
    found = Found()
    files = [p for p in walk(root)]
    rels = {_rel(root, p): p for p in files}

    def put(path: str, rec: dict):
        found.records.setdefault(path, rec)

    # plugins first, so other items can be attached to them
    plugin_dirs: list[str] = []
    for rel, p in rels.items():
        if rel.endswith(".claude-plugin/plugin.json"):
            text = read_text(p, max_bytes)
            folder = rel[: -len(".claude-plugin/plugin.json")].rstrip("/") or "/"
            try:
                manifest = json.loads(text or "")
            except json.JSONDecodeError:
                manifest = {}
            if not isinstance(manifest, dict):
                manifest = {}
            plugin_dirs.append(folder)
            put(folder, {"kind": "plugin", "name": as_name(manifest.get("name")) or PurePosixPath(folder).name or "plugin",
                         "description": clean(manifest.get("description"), dlim),
                         "author": as_name(manifest.get("author")), "license": as_name(manifest.get("license")),
                         "content_hash": content_hash(text, hmin), "platforms": ["claude-code"], "_dir": True})

    skill_dirs: list[str] = []
    for rel, p in rels.items():
        if PurePosixPath(rel).name != "SKILL.md":
            continue
        text = read_text(p, max_bytes)
        if text is None:
            continue
        fm, body = split_front_matter(text)
        folder = str(PurePosixPath(rel).parent)
        path = folder if folder != "." else rel
        skill_dirs.append(path)
        put(path, {"kind": "skill", "name": as_name(fm.get("name")) or PurePosixPath(folder).name or "skill",
                   "description": clean(fm.get("description") or first_paragraph(body), dlim),
                   "license": as_name(fm.get("license")), "content_hash": content_hash(text, hmin),
                   "platforms": ["agent-skills"], "_dir": folder != "."})

    for rel, p in rels.items():
        pp = PurePosixPath(rel)
        if pp.suffix.lower() != ".md" or pp.name.lower() in DOC_NAMES:
            continue
        parents = pp.parts[:-1]
        kind = "agent" if "agents" in parents else "command" if "commands" in parents else None
        if not kind or any(_under(rel, s) for s in skill_dirs):
            continue
        text = read_text(p, max_bytes)
        if text is None:
            continue
        fm, body = split_front_matter(text)
        if kind == "agent" and not (fm.get("name") or fm.get("description")):
            continue
        desc = clean(fm.get("description") or first_paragraph(body), dlim)
        if not desc and not body.strip():
            continue
        put(rel, {"kind": kind, "name": as_name(fm.get("name")) or pp.stem,
                  "description": desc, "content_hash": content_hash(text, hmin),
                  "platforms": ["claude-code"], "_dir": False})

    for rel, p in rels.items():
        pp = PurePosixPath(rel)
        if rel.endswith("hooks/hooks.json"):
            text = read_text(p, max_bytes)
            try:
                data = json.loads(text or "")
            except json.JSONDecodeError:
                continue
            events = sorted((data.get("hooks") or {}).keys()) if isinstance(data, dict) and isinstance(data.get("hooks"), dict) else []
            owner = PurePosixPath(rel).parent.parent.name or "repository"
            put(rel, {"kind": "hook", "name": f"{owner} hooks",
                      "description": clean(data.get("description") if isinstance(data, dict) else "", dlim)
                      or (f"Hooks on: {', '.join(events)}." if events else "Hook configuration."),
                      "content_hash": content_hash(text, hmin), "platforms": ["claude-code"], "_dir": False})
        elif pp.name == ".mcp.json":
            text = read_text(p, max_bytes)
            try:
                data = json.loads(text or "")
            except json.JSONDecodeError:
                continue
            servers = data.get("mcpServers", data) if isinstance(data, dict) else {}
            names = sorted(k for k, v in servers.items() if isinstance(v, dict)) if isinstance(servers, dict) else []
            if not names:
                continue
            put(rel, {"kind": "mcp-server", "name": ", ".join(names)[:200],
                      "description": f"MCP server configuration declaring: {', '.join(names)}.",
                      "requires": [f"mcp:{n}" for n in names],
                      "content_hash": content_hash(text, hmin), "platforms": ["claude-code"], "_dir": False})

    # marketplace entries
    for rel, p in rels.items():
        if not rel.endswith(".claude-plugin/marketplace.json"):
            continue
        base = rel[: -len(".claude-plugin/marketplace.json")].rstrip("/")
        try:
            market = json.loads(read_text(p, max_bytes) or "")
        except json.JSONDecodeError:
            continue
        if not isinstance(market, dict):
            continue
        plugin_root = (market.get("metadata") or {}).get("pluginRoot") or ""
        plugin_root = plugin_root if isinstance(plugin_root, str) else ""
        entries = [e for e in market.get("plugins") or [] if isinstance(e, dict)]

        def local_of(srcv) -> str | None:
            if not isinstance(srcv, str) or re.match(r"^[a-z]+://", srcv) or "github.com" in srcv:
                return None
            local = os.path.normpath(str(PurePosixPath(base or ".", plugin_root or ".", srcv))).replace("\\", "/")
            return "/" if local in (".", "") else local

        shared: dict[str, int] = {}
        for e in entries:
            loc = local_of(e.get("source"))
            if loc:
                shared[loc] = shared.get(loc, 0) + 1
        for entry in entries:
            srcv = entry.get("source")
            name = as_name(entry.get("name")) or "plugin"
            desc = clean(entry.get("description"), dlim)
            gh_repo = None
            local = local_of(srcv)
            if local is not None:
                if local.startswith(".."):
                    continue
                listed = [x for key in ("skills", "agents", "commands") for x in
                          (entry.get(key) if isinstance(entry.get(key), list) else []) if isinstance(x, str)]
                if listed and (shared.get(local, 0) > 1 or local == "/"):
                    # several plugins cut from one folder by explicit lists: the plugin lives in
                    # the marketplace file itself, as `<marketplace.json path>:<plugin name>`
                    vpath = f"{rel}:{slugify(name) or 'plugin'}"
                    plugin_dirs.append(vpath)
                    put(vpath, {"kind": "plugin", "name": name, "description": desc,
                                "author": as_name(entry.get("author")), "license": as_name(entry.get("license")),
                                "content_hash": None, "platforms": ["claude-code"], "_dir": False})
                    for x in listed:
                        member = os.path.normpath(str(PurePosixPath(local if local != "/" else ".", x))).replace("\\", "/")
                        if member.endswith("/SKILL.md"):
                            member = member[: -len("/SKILL.md")]
                        found.members.setdefault(member, vpath)
                    continue
                if local in found.records:
                    rec = found.records[local]
                    if rec.get("kind") == "plugin":
                        rec["description"] = rec.get("description") or desc
                        rec["author"] = rec.get("author") or as_name(entry.get("author"))
                        rec["license"] = rec.get("license") or as_name(entry.get("license"))
                    continue
                if local != "/" and not (root / local).is_dir():
                    continue
                plugin_dirs.append(local)
                put(local, {"kind": "plugin", "name": name, "description": desc,
                            "author": as_name(entry.get("author")), "license": as_name(entry.get("license")),
                            "content_hash": None, "platforms": ["claude-code"], "_dir": True})
                continue
            if isinstance(srcv, dict):
                if srcv.get("source") == "github" and srcv.get("repo"):
                    gh_repo = srcv["repo"]
                elif srcv.get("url"):
                    url = srcv["url"]
                    if "github.com" in url:
                        gh_repo = "/".join(url.split("github.com", 1)[1].strip("/:").split("/")[:2])
            elif isinstance(srcv, str) and "github.com" in srcv:
                gh_repo = "/".join(srcv.split("github.com", 1)[1].strip("/:").split("/")[:2])
            if gh_repo:
                gh_repo = gh_repo[:-4] if gh_repo.endswith(".git") else gh_repo
                try:
                    lead_id = source_id_from_url(f"https://github.com/{gh_repo}")
                except RegistryError:
                    continue
                found.leads.setdefault(lead_id, {"url": f"https://github.com/{gh_repo}", "names": [],
                                                 "description": desc})
                found.leads[lead_id]["names"].append(name)
            else:
                found.skipped_web_leads += 1

    # bundles: part_of and contains
    plugin_dirs = sorted(set(plugin_dirs), key=len, reverse=True)
    for path, rec in found.records.items():
        if rec["kind"] == "plugin":
            continue
        owner = found.members.get(path) or next(
            (d for d in plugin_dirs if ":" not in d and _under(path, d) and path != d), None)
        if owner:
            rec["_part_of"] = owner
            if rec["kind"] == "skill":
                rec["platforms"] = ["agent-skills", "claude-code"]
        elif path.startswith(".claude/") and rec["kind"] == "skill":
            rec["platforms"] = ["agent-skills", "claude-code"]
    for d in plugin_dirs:
        counts: dict[str, int] = {}
        for rec in found.records.values():
            if rec.get("_part_of") == d:
                counts[rec["kind"]] = counts.get(rec["kind"], 0) + 1
        if d in found.records and counts:
            found.records[d]["contains"] = dict(sorted(counts.items()))
    return found


# --- writing --------------------------------------------------------------------------

def url_for(base_url: str, branch: str, path: str, is_dir: bool) -> str:
    if path == "/":
        return base_url
    if ":" in path:  # a plugin defined inside a marketplace.json
        return f"{base_url}/blob/{branch}/{path.split(':', 1)[0]}"
    return f"{base_url}/{'tree' if is_dir else 'blob'}/{branch}/{path}"


def harvest(repo: Repo, sid: str, *, clone_url: str | None = None,
            meta: Callable[[str], dict] | None = github_meta, log=print) -> dict:
    """Harvest one GitHub source. Returns a summary dict."""
    if not sid.startswith("gh:"):
        raise RegistryError(f"{sid}: only GitHub sources can be harvested automatically "
                            "(web sources are added with `ingredient import`)")
    rec = src_mod.get(repo, sid)
    owner_repo = sid[3:]
    base_url = f"https://github.com/{owner_repo}"
    dest = repo.path("clones") / sid[3:].replace("/", "__")
    log(f"{sid}: cloning ...")
    sha, branch = clone(clone_url or rec["url"], dest, repo.limit("clone_timeout_s"), repo.root)
    info = meta(owner_repo) if meta else {}
    found = scan(dest, repo.config["limits"])
    day = today()

    # leads first: an aggregator's entries become discovered sources
    lead_ids = []
    for lead_id, lead in sorted(found.leads.items()):
        if lead_id == sid:
            continue
        names = ", ".join(lead["names"][:3])
        lead_rec = src_mod.build(repo, lead["url"], "collection",
                                 name=lead_id[3:], kinds=["plugin"], access="free",
                                 description=clean(f"Repository of plugin {names} listed in {sid}. "
                                                   + (lead.get("description") or ""), 400),
                                 via=sid, harvest_hint="git clone; listed as a plugin in a marketplace.json")
        src_mod.add(repo, lead_rec, merge=True)
        lead_ids.append(lead_id)

    aggregators = sorted(s for s, r in src_mod.load_all(repo).items()
                         if r.get("type") in AGGREGATOR_TYPES and sid in (r.get("leads_to") or []) and s != sid)
    stars = info.get("stars")
    popularity = {"stars": stars, "as_of": day} if stars is not None else None
    old = {r["id"]: r for r in store.load_source(repo, sid)}
    new_records = []
    for path, f in sorted(found.records.items()):
        iid = f"{sid}#{path}"
        r = {"id": iid, "name": f["name"], "kind": f["kind"], "description": f.get("description") or "",
             "source": sid, "url": url_for(base_url, branch, path, f.get("_dir", False)),
             "path": path if path != "/" else None, "ref": sha, "content_hash": f.get("content_hash"),
             "platforms": f.get("platforms"), "part_of": f"{sid}#{f['_part_of']}" if f.get("_part_of") else None,
             "contains": f.get("contains"), "author": f.get("author") or owner_repo.split("/")[0],
             "license": f.get("license") or info.get("license") or rec.get("license"),
             "popularity": popularity, "requires": f.get("requires"),
             "seen_in": aggregators if (f["kind"] == "plugin" and not f.get("_part_of")) else None,
             "added_by": "harvest", "harvested": day}
        if not r["description"]:
            r["description"] = f"{f['kind'].capitalize()} {f['name']} in {owner_repo}."
        new_records.append(store.merge_curated(r, old.get(iid)))
    new_ids = {r["id"] for r in new_records}
    kept, dropped = [], []
    for iid, o in old.items():
        if iid in new_ids:
            continue
        if o.get("added_by") == "import":
            kept.append(o)
        elif any(k in o for k in store.CURATED) or o.get("domains_by") == "curated":
            o["removed"] = o.get("removed") or day
            kept.append(o)
        else:
            dropped.append(iid)
    store.write_source(repo, sid, new_records + kept)

    counts: dict[str, int] = {}
    for r in new_records:
        counts[r["kind"]] = counts.get(r["kind"], 0) + 1
    note = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
    if lead_ids:
        note += (", " if note else "") + f"{len(lead_ids)} leads to other repositories"
    if found.skipped_web_leads:
        note += f", {found.skipped_web_leads} non-GitHub entries not followed"
    rec = src_mod.get(repo, sid)
    rec.setdefault("scans", []).append({"on": day, "method": "git-clone", "coverage": "full",
                                        "found": len(new_records), "ref": sha[:7],
                                        "by": "registry.py harvest", "note": note})
    if new_records:
        rec["status"], rec["status_note"] = "harvested", ""
    elif lead_ids:
        rec["status"], rec["status_note"] = "mined", ""
    else:
        rec["status"], rec["status_note"] = "partial", "no ingredient layout recognised by the harvester"
    if lead_ids:
        rec["leads_to"] = sorted(set((rec.get("leads_to") or []) + lead_ids))
    if popularity:
        rec["popularity"] = popularity
    if info.get("license") and not rec.get("license"):
        rec["license"] = info["license"]
    rec["size"] = f"{len(new_records)} ingredients ({day})"
    kinds = sorted(set(rec.get("kinds") or []) | set(counts))
    rec["kinds"] = kinds or rec.get("kinds") or []
    src_mod.save(repo, rec)
    return {"source": sid, "found": len(new_records), "by_kind": counts, "leads": len(lead_ids),
            "removed_kept": sum(1 for o in kept if o.get("removed")), "dropped": dropped, "ref": sha}


def queued(repo: Repo, limit: int | None = None) -> list[str]:
    order = {"high": 0, "normal": 1, "low": 2}
    recs = [(order.get(r.get("priority", "normal"), 1), sid) for sid, r in src_mod.load_all(repo).items()
            if r.get("status") == "queued" and sid.startswith("gh:")]
    ids = [sid for _, sid in sorted(recs)]
    return ids[:limit] if limit else ids
