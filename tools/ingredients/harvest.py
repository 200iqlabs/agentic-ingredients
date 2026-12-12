"""Harvest a GitHub source: shallow clone, recognise ingredients by layout, write the JSONL.

Safety (docs/contract.md -> Safety): everything in a clone is untrusted. This module only
reads text files: it never executes, imports or installs anything from a clone, never runs a
process with a clone as its working directory, clones without submodules and without LFS,
skips symbolic links and files above the size limit. Layout recognition: layouts.py.

The clone has no working tree: the files are read from its commit in git's object store
(`CommitFiles`), so a path Windows cannot write - longer than 260 characters, a reserved name
such as `aux` or `con`, a `:` in a name, two names that differ only in case - is read there as on
macOS and Linux, and every station gets the same records from the same commit.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import Callable

from . import sources as src_mod
from . import store
from .core import RegistryError, Repo, ingredients_file, remove_tree, source_file, today
from .layouts import Rules, clean, decode_text, marketplace_plugin, scan, tree_order, under

AGGREGATOR_TYPES = {"aggregator", "marketplace", "awesome-list", "registry"}
CONTAINER_KINDS = {"plugin", "team", "system", "workflow"}


# --- git and GitHub -------------------------------------------------------------------

# No LFS downloads, no fsmonitor daemon; core.longpaths lets Git for Windows write the clone's own .git
# files under a deep repository root (other gits ignore the key).
GIT_CONFIG = ["-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false",
              "-c", "core.fsmonitor=false", "-c", "core.longpaths=true"]


def git_env() -> dict:
    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1")


def git(args: list[str], timeout: int, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *GIT_CONFIG, *args], cwd=str(cwd), env=git_env(), capture_output=True,
                          timeout=timeout)


def clone(url: str, dest: Path, timeout: int, cwd: Path) -> tuple[str, str]:
    """Fresh shallow clone without a working tree; returns (commit sha, branch name)."""
    if dest.exists():
        remove_tree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    res = git(["clone", "--depth", "1", "--no-recurse-submodules", "--single-branch", "--no-checkout", "--quiet",
               url, str(dest)], timeout, cwd)
    if res.returncode != 0:
        raise RegistryError(f"git clone {url} failed: {res.stderr.decode('utf-8', 'replace').strip()}")
    gitdir = ["--git-dir", str(dest / ".git")]
    sha = git(gitdir + ["rev-parse", "HEAD"], 60, cwd).stdout.decode().strip()
    branch = git(gitdir + ["symbolic-ref", "--short", "HEAD"], 60, cwd).stdout.decode().strip()
    return sha, branch or "HEAD"


class CommitFiles:
    """The files of a clone's HEAD commit, as layouts.scan reads them - from git's object store, never
    from a checkout. Symbolic links (mode 120000) and submodules (160000) are not files here: a link
    would point outside the repository, and Windows would check it out as a plain file holding the
    target. `with CommitFiles(...) as files:` - the one `git cat-file` process ends with the block."""

    def __init__(self, dest: Path, timeout: int, cwd: Path):
        self.gitdir = ["--git-dir", str(dest / ".git")]
        self.cwd = cwd
        self.blobs: dict[str, tuple[str, int]] = {}   # path -> (object id, size in bytes)
        self.links: set[str] = set()
        self.dirs: set[str] = set()
        self._cat: subprocess.Popen | None = None
        res = git(self.gitdir + ["ls-tree", "-r", "-z", "-l", "--full-tree", "HEAD"], timeout, cwd)
        if res.returncode != 0:
            if git(self.gitdir + ["rev-parse", "--verify", "--quiet", "HEAD"], timeout, cwd).returncode != 0:
                return  # an empty repository: no commit, no files
            raise RegistryError(f"git ls-tree in {dest.name} failed: {res.stderr.decode('utf-8', 'replace').strip()}")
        for entry in res.stdout.split(b"\0"):
            head, _, raw = entry.partition(b"\t")
            fields = head.split()
            if len(fields) != 4 or not raw:
                continue
            mode, kind, oid, size = fields
            path = raw.decode("utf-8", "replace")
            parts = path.split("/")
            self.dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
            if mode == b"120000":
                self.links.add(path)
            elif mode == b"160000":
                self.dirs.add(path)            # a submodule: an empty folder in a checkout
            elif kind == b"blob":
                self.blobs[path] = (oid.decode("ascii"), int(size))

    def paths(self) -> list[str]:
        return tree_order(self.blobs)

    def is_dir(self, rel: str) -> bool:
        return rel in self.dirs

    def read(self, rel: str, max_bytes: int) -> str | None:
        """Text of a file of the commit; None for a missing, big or binary file."""
        oid, size = self.blobs.get(rel, (None, 0))
        if oid is None or size > max_bytes:
            return None
        if self._cat is None:
            self._cat = subprocess.Popen(["git", *GIT_CONFIG, *self.gitdir, "cat-file", "--batch"], cwd=str(self.cwd),
                                         env=git_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL)
        try:
            self._cat.stdin.write(oid.encode("ascii") + b"\n")
            self._cat.stdin.flush()
            header = self._cat.stdout.readline().split()   # <oid> blob <size>, or <oid> missing
            if header and (len(header) != 3 or header[1] != b"blob"):
                return None
            size = int(header[2]) if header else -1
            data = self._cat.stdout.read(size) if header else b""
            self._cat.stdout.read(1)                        # the LF after the content
        except OSError as exc:
            raise RegistryError(f"git cat-file stopped while reading {rel}: {exc}") from exc
        if len(data) != size:   # the process ended: every later file would read as missing, so the harvest stops
            raise RegistryError(f"git cat-file stopped while reading {rel}")
        return decode_text(data)

    def close(self) -> None:
        if self._cat is not None:
            try:
                self._cat.stdin.close()
            except OSError:
                pass   # the process already ended
            try:
                self._cat.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self._cat.kill()
                self._cat.wait()
            self._cat.stdout.close()
            self._cat = None

    def __enter__(self) -> "CommitFiles":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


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
            "full_name": data.get("full_name"), "default_branch": data.get("default_branch")}




# --- renamed repositories -----------------------------------------------------------

def _rewrite_id(value, old: str, new: str):
    if isinstance(value, str) and (value == old or value.startswith(old + "#")):
        return new + value[len(old):]
    if isinstance(value, list):
        return [_rewrite_id(v, old, new) for v in value]
    return value


def rename_source(repo: Repo, old: str, new: str, full_name: str, log=print) -> str:
    """Move a source and its ingredients to the repository's current name; every reference follows.

    The old id stays in `aliases` of the record, so adding the old URL again finds it.
    """
    old_rec = src_mod.get(repo, old)
    if src_mod.exists(repo, new):
        target = src_mod.get(repo, new)
        log(f"{old}: renamed upstream to {new}, which is already a source - merging into it")
    else:
        target = dict(old_rec, id=new, url=f"https://github.com/{full_name}")
        log(f"{old}: renamed upstream to {new} - the record moves to the new name")
    target["aliases"] = sorted(set((target.get("aliases") or []) + (old_rec.get("aliases") or []) + [old]))
    for key in ("leads_to",):
        merged = list(dict.fromkeys((target.get(key) or []) + (old_rec.get(key) or [])))
        if merged:
            target[key] = merged
    src_mod.save(repo, target)
    source_file(repo, old).unlink()
    # ingredients of the old id move to the new file with rewritten ids
    moved = store.load_source(repo, old)
    if moved:
        current = {r["id"]: r for r in store.load_source(repo, new)}
        for r in moved:
            r = {k: _rewrite_id(v, old, new) if k in ("id", "source", "part_of", "duplicate_of") else v
                 for k, v in r.items()}
            r["path"] = r.get("path")
            current.setdefault(r["id"], r)
        store.write_source(repo, new, list(current.values()))
        ingredients_file(repo, old).unlink()
    # references elsewhere
    for sid, rec in src_mod.load_all(repo).items():
        if old in (rec.get("leads_to") or []):
            rec["leads_to"] = sorted(set(_rewrite_id(rec["leads_to"], old, new)))
            src_mod.save(repo, rec)
    by_file: dict = {}
    for r in store.load_all(repo):
        by_file.setdefault(r["_file"], []).append(r)
    for path, recs in by_file.items():
        changed = False
        for r in recs:
            for key in ("part_of", "duplicate_of", "seen_in"):
                if r.get(key):
                    nv = _rewrite_id(r[key], old, new)
                    if nv != r[key]:
                        r[key], changed = nv, True
        if changed:
            store.write_source(repo, store.source_of_file(repo, path), recs)
    return new


# --- writing --------------------------------------------------------------------------

def url_for(base_url: str, branch: str, path: str, is_dir: bool) -> str:
    if path == "/":
        return base_url
    market = marketplace_plugin(path)   # a plugin defined inside a marketplace.json
    if market:
        return f"{base_url}/blob/{branch}/{market}"
    return f"{base_url}/{'tree' if is_dir else 'blob'}/{branch}/{path}"


def _write_lead_stubs(repo: Repo, sid: str, lead_id: str, lead: dict, day: str) -> int:
    """A plugin entry pointing at another repository: a stub record in that repository's file."""
    plugins = lead.get("plugins") or []
    if not plugins:
        return 0
    recs = store.load_source(repo, lead_id)
    by_id = {r["id"]: r for r in recs}
    written = 0
    for p in plugins:
        iid = f"{lead_id}#{p['path']}"
        cur = by_id.get(iid)
        if cur is not None and cur.get("added_by") != "lead":
            cur["seen_in"] = sorted(set((cur.get("seen_in") or []) + [sid]))
            continue
        url = lead["url"] if p["path"] == "/" else f"{lead['url']}/tree/HEAD/{p['path']}"
        stub = {"id": iid, "name": p["name"], "kind": "plugin",
                "description": p.get("description") or f"Plugin {p['name']} listed in {sid}.",
                "source": lead_id, "url": url, "path": p["path"] if p["path"] != "/" else None,
                "platforms": ["claude-code"], "author": p.get("author") or lead_id[3:].split("/")[0],
                "license": p.get("license"),
                "seen_in": sorted(set(((cur or {}).get("seen_in") or []) + [sid])),
                "added_by": "lead", "harvested": day}
        by_id[iid] = store.merge_curated(stub, cur)
        written += 1
    store.write_source(repo, lead_id, list(by_id.values()))
    return written


def harvest(repo: Repo, sid: str, *, clone_url: str | None = None,
            meta: Callable[[str], dict] | None = github_meta, log=print) -> dict:
    """Harvest one GitHub source. Returns a summary dict."""
    if not sid.startswith("gh:"):
        raise RegistryError(f"{sid}: only GitHub sources can be harvested automatically "
                            "(web sources are added with `ingredient import`)")
    rec = src_mod.get(repo, sid)
    info = meta(sid[3:]) if meta else {}
    renamed_from = None
    full = info.get("full_name")
    if full and f"gh:{full.lower()}" != sid:
        renamed_from = sid
        sid = rename_source(repo, sid, f"gh:{full.lower()}", full, log=log)
        rec = src_mod.get(repo, sid)
    owner_repo = full or sid[3:]
    base_url = f"https://github.com/{owner_repo}"
    rules = Rules.from_record(rec.get("harvest_rules"))
    dest = repo.path("clones") / sid[3:].replace("/", "__")
    log(f"{sid}: cloning ...")
    sha, branch = clone(clone_url or base_url, dest, repo.limit("clone_timeout_s"), repo.root)
    with CommitFiles(dest, repo.limit("clone_timeout_s"), repo.root) as files:
        found = scan(files, repo.config["limits"], rules, mine_links=rec.get("type") == "awesome-list")
    has_submodules = ".gitmodules" in files.blobs
    day = today()

    # leads: an aggregator's entries become discovered sources (and stub plugin records there)
    lead_ids, stubs = [], 0
    for lead_id, lead in sorted(found.leads.items()):
        if lead_id == sid:
            continue
        names = ", ".join(lead["names"][:3])
        if lead.get("from_list"):
            desc = f"Repository linked from the list {sid}."
            hint = "git clone; found as a link in a list - layout unknown"
            kinds = rec.get("kinds") or ["skill"]
        else:
            desc = clean(f"Repository of plugin {names} listed in {sid}. " + (lead.get("description") or ""), 400)
            hint = "git clone; listed as a plugin in a marketplace.json"
            kinds = ["plugin"]
        lead_rec = src_mod.build(repo, lead["url"], "collection", name=lead_id[3:], kinds=kinds, access="free",
                                 description=desc, via=sid, harvest_hint=hint)
        outcome, saved, _ = src_mod.add(repo, lead_rec, merge=True)
        target = saved.get("id", lead_id) if outcome in ("merged", "exists") else lead_id
        if not src_mod.exists(repo, target):
            continue
        lead_ids.append(target)
        stubs += _write_lead_stubs(repo, sid, target, lead, day)

    aggregators = sorted(s for s, r in src_mod.load_all(repo).items()
                         if r.get("type") in AGGREGATOR_TYPES and sid in (r.get("leads_to") or []) and s != sid)
    stars = info.get("stars")
    popularity = {"stars": stars, "as_of": day} if stars is not None else None
    old = {r["id"]: r for r in store.load_source(repo, sid)}
    # folders that hold a whole written by `ingredient import` (a system, a team): items under them
    containers = {("/" if r["id"].endswith("#/") else r.get("path") or r["id"].split("#", 1)[1]): r["id"]
                  for r in old.values() if r.get("added_by") == "import" and r.get("kind") in CONTAINER_KINDS}
    new_records = []
    for path, f in sorted(found.records.items()):
        iid = f"{sid}#{path}"
        part = found.members.get(path)  # explicit marketplace lists win
        if not part:
            # the narrowest whole the item lies in: a plugin folder or an imported system/team
            candidates = [c for c in containers if under(path, c) and path != c]
            if f.get("_part_of"):
                candidates.append(f["_part_of"])
            part = max(candidates, key=lambda c: -1 if c == "/" else len(c), default=None)
        part_id = (containers.get(part) or f"{sid}#{part}") if part else None
        r = {"id": iid, "name": f["name"], "kind": f["kind"], "description": f.get("description") or "",
             "source": sid, "url": url_for(base_url, branch, path, f.get("_dir", False)),
             "path": path if path != "/" else None, "ref": sha, "content_hash": f.get("content_hash"),
             "platforms": f.get("platforms"), "part_of": part_id if part_id != iid else None,
             "contains": f.get("contains"), "author": f.get("author") or owner_repo.split("/")[0],
             "license": f.get("license") or info.get("license") or rec.get("license"),
             "popularity": popularity, "requires": f.get("requires"),
             "seen_in": aggregators if (f["kind"] == "plugin" and not f.get("_part_of")) else None,
             "added_by": "harvest", "harvested": day}
        if not r["description"]:
            r["description"] = f"{f['kind'].capitalize()} {f['name']} in {owner_repo}."
        prev = old.get(iid)
        if prev and prev.get("added_by") == "import":
            # written with judgement: keep it, fill in only what the harvest knows and it lacks
            for key in ("ref", "content_hash", "url", "author", "license", "popularity", "part_of", "requires"):
                if r.get(key) and not prev.get(key):
                    prev[key] = r[key]
            prev["platforms"] = list(dict.fromkeys((prev.get("platforms") or []) + (r.get("platforms") or [])))
            r = prev
        else:
            if prev and prev.get("added_by") == "lead":
                r["seen_in"] = sorted(set((r.get("seen_in") or []) + (prev.get("seen_in") or []))) or None
            r = store.merge_curated(r, prev)
        new_records.append(r)
    # contains: counts of what each bundle holds (folder plugins, marketplace plugins, imported wholes)
    counts_by_part: dict[str, dict] = {}
    for r in new_records:
        if r.get("part_of"):
            c = counts_by_part.setdefault(r["part_of"], {})
            c[r["kind"]] = c.get(r["kind"], 0) + 1
    new_ids = {r["id"] for r in new_records}
    kept, dropped = [], []
    for iid, o in old.items():
        if iid in new_ids:
            continue
        if o.get("added_by") in ("import", "lead"):
            kept.append(o)
        elif any(k in o for k in store.CURATED) or o.get("domains_by") == "curated":
            o["removed"] = o.get("removed") or day
            kept.append(o)
        else:
            dropped.append(iid)
    # an imported whole inside another imported whole (a department of a system) points at it
    for cpath, cid in containers.items():
        crec = next((r for r in new_records + kept if r["id"] == cid), None)
        if crec is not None and not crec.get("part_of") and cpath != "/":
            outer = [c for c in containers if c != cpath and under(cpath, c)]
            if outer:
                crec["part_of"] = containers[max(outer, key=lambda c: -1 if c == "/" else len(c))]
    for r in new_records + kept:
        if r["id"] in counts_by_part and not r.get("removed"):
            r["contains"] = dict(sorted(counts_by_part[r["id"]].items()))
    store.write_source(repo, sid, new_records + kept)

    counts: dict[str, int] = {}
    for r in new_records:
        counts[r["kind"]] = counts.get(r["kind"], 0) + 1
    parts = [f"{n} {k}" for k, n in sorted(counts.items())]
    if lead_ids:
        parts.append(f"{len(lead_ids)} leads to other repositories")
    if found.skipped_web_leads:
        parts.append(f"{found.skipped_web_leads} non-GitHub entries not followed")
    if found.translations:
        parts.append(f"{found.translations} translated files skipped")
    if found.copies_merged:
        parts.append(f"{found.copies_merged} per-tool copies merged into their originals")
    if renamed_from:
        parts.append(f"renamed from {renamed_from}")
    rec = src_mod.get(repo, sid)
    rec.setdefault("scans", []).append({"on": day, "method": "git-clone", "coverage": "full",
                                        "found": len(new_records), "ref": sha[:7],
                                        "by": "registry.py harvest", "note": ", ".join(parts)})
    if has_submodules:
        rec["status"], rec["status_note"] = "partial", "git submodules are not harvested (cloned without them)"
        rec["scans"][-1]["coverage"] = "sample"
    elif new_records:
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
    rec["kinds"] = sorted(set(rec.get("kinds") or []) | set(counts)) or rec.get("kinds") or []
    src_mod.save(repo, rec)
    return {"source": sid, "found": len(new_records), "by_kind": counts, "leads": len(lead_ids),
            "stubs": stubs, "removed_kept": sum(1 for o in kept if o.get("removed")), "dropped": dropped,
            "ref": sha, "renamed_from": renamed_from, "size": rec.get("size"), "status": rec["status"],
            "translations": found.translations, "copies_merged": found.copies_merged}


def queued(repo: Repo, limit: int | None = None, priority: str | None = None) -> list[str]:
    order = {"high": 0, "normal": 1, "low": 2}
    recs = [(order.get(r.get("priority", "normal"), 1), sid) for sid, r in src_mod.load_all(repo).items()
            if r.get("status") == "queued" and sid.startswith("gh:")
            and (priority is None or r.get("priority", "normal") == priority)]
    ids = [sid for _, sid in sorted(recs)]
    return ids[:limit] if limit else ids
