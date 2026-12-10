"""The computed index as a file of a GitHub Release (docs/contract.md -> Embeddings and search).

Computing `index/ingredients.sqlite` from zero takes about two hours, so one station computes it and a
person publishes it; every other station downloads it and refreshes it with `index`, which embeds only
the records whose text changed since the commit the index was computed from.

- `publish-index` checks that the index is current with ingredients/, that nothing is uncommitted and
  that HEAD is on origin (the manifest names that commit, so it has to exist publicly), packs a compact
  copy with gzip, writes the manifest and creates the release with `gh release create`. Publishing is
  a person's act: without `--dry-run` it runs only on their word; `--dry-run` does all but the sending.
- `fetch-index` reads the releases through `gh` when it is installed and logged in, otherwise through
  the public API with urllib (no key), takes the newest `index-*` release whose manifest names this
  station's model, checks the size and sha256 of the archive and of the unpacked file, and installs it
  atomically; a local index that is newer is kept unless `--force`.

Downloaded bytes are data: they are only hashed, unpacked and opened as SQLite. File names come from
config.yaml (`index_release`), never from a manifest.
"""
from __future__ import annotations

import datetime as _dt
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from typing import Callable

from . import search
from .core import RegistryError, Repo, today

CHUNK = 1 << 20
FORMAT = 1                     # manifest format; a station refuses a manifest of another format
MANIFEST_MAX = 64 * 1024
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
RUNNER = subprocess.run        # how gh is started; tests put a fake here


def settings(repo: Repo) -> dict:
    cfg = repo.config.get("index_release") or {}
    missing = [k for k in ("repo", "tag_prefix", "archive", "manifest", "api") if not cfg.get(k)]
    if missing:
        raise RegistryError(f"config.yaml -> index_release lacks {', '.join(missing)}")
    return cfg


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def mb(n: int) -> str:
    return f"{n / 1e6:.1f} MB"


def _mtime_iso(path: Path) -> str:
    return _dt.datetime.fromtimestamp(path.stat().st_mtime, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _count(path: Path) -> int:
    db = _ro(path)
    try:
        return int(db.execute("SELECT count(*) FROM items").fetchone()[0])
    finally:
        db.close()


# --- publish --------------------------------------------------------------------------------

def _uncommitted(repo: Repo) -> list[str]:
    """Paths with uncommitted changes, and untracked files inside ingredients/ (an index built from
    them would not be the index of the commit the manifest names)."""
    out = search.git(repo, "status", "--porcelain", "--untracked-files=all")
    if out is None:
        return ["(git status failed)"]
    rel = repo.config["paths"]["ingredients"].rstrip("/") + "/"
    paths = []
    for line in out.splitlines():
        code, path = line[:2], line[3:]
        if code == "??" and not path.startswith(rel):
            continue
        paths.append(path)
    return paths


def _origin_branches(repo: Repo) -> list[str]:
    out = search.git(repo, "for-each-ref", "--contains", "HEAD", "--format=%(refname:short)", "refs/remotes/origin")
    return [b for b in (out or "").splitlines() if b and b != "origin" and not b.endswith("/HEAD")]


def _snapshot(src: Path, dst: Path) -> None:
    """A compact, consistent copy of the index (free pages dropped), read without writing to it."""
    db = _ro(src)
    try:
        db.execute("VACUUM INTO ?", (str(dst),))
    finally:
        db.close()


def _stamp(path: Path, values: dict) -> int:
    """Write what the copy reflects into its meta; drop the publishing station's file fingerprint.
    Returns the vector dimensions."""
    db = sqlite3.connect(path)
    try:
        db.execute("DELETE FROM meta WHERE key = 'files'")
        db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", [(k, str(v)) for k, v in values.items()])
        row = db.execute("SELECT vec FROM items WHERE vec IS NOT NULL LIMIT 1").fetchone()
        db.commit()
    finally:
        db.close()
    return len(row[0]) // 4 if row and row[0] else 0


def _gzip(src: Path, dst: Path) -> None:
    # no file name and no time in the header: the same index packs to the same bytes
    with open(src, "rb") as fin, open(dst, "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as gz:
        shutil.copyfileobj(fin, gz, CHUNK)


def _gh(runner, args: list[str]) -> subprocess.CompletedProcess | None:
    """Run gh; None when it is not installed."""
    try:
        return runner(["gh", *args], capture_output=True, text=True)
    except FileNotFoundError:
        return None


def publish(repo: Repo, *, dry_run: bool = False, log: Callable = print, runner=None) -> dict:
    """Check, pack and (unless dry_run) create the release. Returns what was or would be sent and the
    failed checks; without dry_run a failed check stops it before anything is packed."""
    runner = runner or RUNNER
    cfg = settings(repo)
    path = repo.path("index")
    meta = search.read_meta(path)
    if not meta.get("model"):
        raise RegistryError("no index to publish - compute it first: tools/py tools/registry.py index")
    state = search.checkout_state(repo)
    commit = state["commit"]
    if not commit:
        raise RegistryError(f"{repo.root} is not a git checkout - a published index has to name the commit "
                            "it was computed from")
    records = _count(path)
    rel_index = path.relative_to(repo.root).as_posix()
    log(f"{rel_index}: {records} records, model {meta['model']}, computed {meta.get('built') or _mtime_iso(path)}")
    tag = f"{cfg['tag_prefix']}{today().replace('-', '')}-{commit[:7]}"

    checks: list[tuple[bool, str]] = []

    def check(ok: bool, good: str, bad: str) -> None:
        checks.append((ok, good if ok else bad))

    check(meta.get("schema") == search.SCHEMA_VERSION, f"index layout {search.SCHEMA_VERSION}, the one the tools read",
          f"the index has layout {meta.get('schema')}, the tools read {search.SCHEMA_VERSION} - "
          "recompute it: tools/py tools/registry.py index")
    check(search.is_current(repo, meta), "the index is current with ingredients/",
          "the index is older than ingredients/ - refresh it first: tools/py tools/registry.py index")
    dirty = _uncommitted(repo)
    check(not dirty, "nothing uncommitted",
          "uncommitted changes (" + ", ".join(dirty[:5]) + (f" and {len(dirty) - 5} more" if len(dirty) > 5 else "")
          + ") - commit them and push, then publish")
    reached = search.git(repo, "fetch", "--quiet", "origin") is not None
    branches = _origin_branches(repo)
    check(bool(branches), f"HEAD {commit[:7]} is on {', '.join(branches[:3])}"
          + ("" if reached else " (origin not reachable: as last fetched)"),
          f"HEAD {commit[:7]} is not on origin" + ("" if reached else " (origin not reachable: as last fetched)")
          + " - the manifest would name a commit nobody else has; push first, then publish")
    auth = _gh(runner, ["auth", "status"])
    check(auth is not None and auth.returncode == 0, "gh is installed and logged in",
          "gh (GitHub CLI) is not installed - publishing needs it" if auth is None
          else "gh is not logged in - log in first: gh auth login")
    if auth is not None and auth.returncode == 0:
        exists = _gh(runner, ["release", "view", tag, "--repo", cfg["repo"]])
        check(exists is None or exists.returncode != 0, f"no release {tag} yet",
              f"release {tag} exists already - this commit's index was published today")
    log("checks:")
    for ok, text in checks:
        log(f"  {'ok  ' if ok else 'FAIL'}  {text}")
    problems = [text for ok, text in checks if not ok]
    if problems and not dry_run:
        raise RegistryError(f"not published - {len(problems)} check(s) failed (above); nothing was packed or sent")

    work = path.parent / ".publish"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        log("packing: a compact copy (VACUUM INTO), stamped with the commit, then gzip ...")
        copy = work / path.name
        _snapshot(path, copy)
        built = meta.get("built") or _mtime_iso(path)
        dims = _stamp(copy, {"commit": commit, "ingredients_tree": state["tree"] or "", "built": built})
        sqlite_sha, sqlite_bytes = sha256_file(copy), copy.stat().st_size
        archive = work / cfg["archive"]
        _gzip(copy, archive)
        copy.unlink()
        archive_sha, archive_bytes = sha256_file(archive), archive.stat().st_size
        manifest = {
            "format": FORMAT, "model": meta["model"], "dimensions": dims, "schema": meta.get("schema"),
            "records": records, "commit": commit, "ingredients_tree": state["tree"], "built": built,
            "published": search.utc_now(), "tag": tag, "repository": cfg["repo"], "compression": "gzip",
            "archive": {"name": cfg["archive"], "bytes": archive_bytes, "sha256": archive_sha},
            "sqlite": {"name": path.name, "bytes": sqlite_bytes, "sha256": sqlite_sha},
        }
        mpath = work / cfg["manifest"]
        mpath.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
        title = f"Search index {today()} - {records} records, {meta['model']}"
        notes = (f"The vector index of the registry at commit {commit}: {records} records embedded with "
                 f"{meta['model']} ({dims} dimensions), computed {built}.\n\n"
                 f"Download and install it on a station: `tools/py tools/registry.py fetch-index`; then "
                 f"`tools/py tools/registry.py index` embeds only what changed since this commit.\n\n"
                 f"{cfg['archive']}: {archive_bytes} bytes, sha256 {archive_sha}\n"
                 f"{path.name} (unpacked): {sqlite_bytes} bytes, sha256 {sqlite_sha}")
        cmd = ["gh", "release", "create", tag, str(archive), str(mpath), "--repo", cfg["repo"], "--target", commit,
               "--title", title, "--notes", notes]
        log(f"  {cfg['archive']}: {mb(archive_bytes)} ({archive_bytes} bytes), sha256 {archive_sha}")
        log(f"  unpacks to {path.name}: {mb(sqlite_bytes)} ({sqlite_bytes} bytes), sha256 {sqlite_sha}")
        log(f"  {cfg['manifest']}:")
        for line in json.dumps(manifest, indent=1).splitlines():
            log("    " + line)
        result = {"tag": tag, "manifest": manifest, "command": cmd, "problems": problems, "published": False}
        if dry_run:
            shown_dir = (Path(rel_index).parent / ".publish").as_posix()   # "/" on Windows too
            shown = [f"{shown_dir}/{Path(c).name}" if c in (str(archive), str(mpath)) else c for c in cmd]
            log("dry run - nothing sent. Would run:")
            log("  " + shlex.join(shown))
            if problems:
                log(f"not publishable yet: {len(problems)} check(s) failed (above)")
            return result
        log(f"creating release {tag} on {cfg['repo']} ...")
        res = runner(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RegistryError("gh release create failed: " + ((res.stderr or res.stdout or "").strip()[:600]))
        log(f"published {tag}: {(res.stdout or '').strip()}")
        result["published"] = True
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --- fetch: transports ----------------------------------------------------------------------

class HttpTransport:
    """The public GitHub API through urllib: no key, no account (60 API requests an hour per address;
    a fetch makes one, the downloads come from github.com and do not count)."""
    name = "the public GitHub API"

    def __init__(self, repo: Repo, opener=None):
        cfg = settings(repo)
        web = repo.config.get("web") or {}
        self.api, self.slug = cfg["api"].rstrip("/"), cfg["repo"]
        self.ua = web.get("user_agent", "agentic-ingredients-registry")
        self.timeout = int(web.get("timeout_s", 60))
        self.opener = opener or urllib.request.urlopen

    def _open(self, url: str, accept: str):
        if not url.startswith("https://"):
            raise RegistryError(f"not an https address: {url}")
        req = urllib.request.Request(url, headers={"User-Agent": self.ua, "Accept": accept})
        try:
            return self.opener(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            hint = " - the public API allows 60 requests an hour; try later or log in to gh" if exc.code in (403, 429) else ""
            raise RegistryError(f"GitHub answered {exc.code} for {url}{hint}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise RegistryError(f"GitHub could not be reached ({exc})") from exc

    def releases(self) -> list:
        with self._open(f"{self.api}/repos/{self.slug}/releases?per_page=100", "application/vnd.github+json") as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, list):
            raise RegistryError("GitHub's answer is not a list of releases")
        return data

    def read(self, release: dict, asset: dict, limit: int) -> bytes:
        with self._open(str(asset.get("browser_download_url") or ""), "application/octet-stream") as resp:
            data = resp.read(limit + 1)
        if len(data) > limit:
            raise RegistryError(f"{asset.get('name')} is larger than {limit} bytes")
        return data

    def download(self, release: dict, asset: dict, dest: Path, limit: int, progress=None) -> None:
        n = 0
        with self._open(str(asset.get("browser_download_url") or ""), "application/octet-stream") as resp, \
                open(dest, "wb") as out:
            while chunk := resp.read(CHUNK):
                n += len(chunk)
                if n > limit:
                    raise RegistryError(f"{asset.get('name')} is larger than its manifest says - download stopped")
                out.write(chunk)
                if progress:
                    progress(n)


class GhTransport:
    """GitHub CLI, when it is installed and logged in (higher limits, the same public release)."""
    name = "gh"

    def __init__(self, repo: Repo, runner=None):
        self.slug = settings(repo)["repo"]
        self.runner = runner or RUNNER

    def _run(self, args: list[str]) -> bytes:
        try:
            res = self.runner(["gh", *args], capture_output=True)
        except FileNotFoundError as exc:
            raise RegistryError("gh is not installed") from exc
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", "replace") if isinstance(res.stderr, bytes) else str(res.stderr or "")
            raise RegistryError(f"gh {args[0]} failed: {err.strip()[:300]}")
        return res.stdout if isinstance(res.stdout, bytes) else str(res.stdout or "").encode("utf-8")

    def releases(self) -> list:
        data = json.loads(self._run(["api", f"repos/{self.slug}/releases?per_page=100"]).decode("utf-8"))
        if not isinstance(data, list):
            raise RegistryError("gh api did not answer with a list of releases")
        return data

    def read(self, release: dict, asset: dict, limit: int) -> bytes:
        data = self._run(["api", "-H", "Accept: application/octet-stream",
                          f"repos/{self.slug}/releases/assets/{int(asset['id'])}"])
        if len(data) > limit:
            raise RegistryError(f"{asset.get('name')} is larger than {limit} bytes")
        return data

    def download(self, release: dict, asset: dict, dest: Path, limit: int, progress=None) -> None:
        self._run(["release", "download", str(release["tag_name"]), "--repo", self.slug,
                   "--pattern", str(asset["name"]), "--output", str(dest), "--clobber"])
        if not dest.exists() or dest.stat().st_size > limit:
            raise RegistryError(f"gh did not download {asset.get('name')} as its manifest describes it")


def _releases(repo: Repo, transport, log: Callable):
    if transport is not None:
        return transport, transport.releases()
    if shutil.which("gh"):
        gh = GhTransport(repo)
        try:
            return gh, gh.releases()
        except RegistryError as exc:
            log(f"gh did not answer ({exc}); reading the public API without it")
    http = HttpTransport(repo)
    return http, http.releases()


# --- fetch ----------------------------------------------------------------------------------

def check_manifest(m) -> None:
    if not isinstance(m, dict) or m.get("format") != FORMAT:
        raise RegistryError(f"manifest format {m.get('format') if isinstance(m, dict) else '?'}, these tools read {FORMAT}")
    if not isinstance(m.get("model"), str) or not m["model"]:
        raise RegistryError("manifest names no model")
    if not COMMIT_RE.match(str(m.get("commit") or "")):
        raise RegistryError("manifest names no commit")
    if not isinstance(m.get("records"), int) or not isinstance(m.get("built"), str):
        raise RegistryError("manifest lacks records or built")
    for part in ("archive", "sqlite"):
        p = m.get(part)
        if not (isinstance(p, dict) and SHA_RE.match(str(p.get("sha256") or ""))
                and isinstance(p.get("bytes"), int) and p["bytes"] > 0):
            raise RegistryError(f"manifest lacks the size or sha256 of the {part}")


def _is_ancestor(repo: Repo, older: str, newer: str) -> bool:
    return search.git(repo, "merge-base", "--is-ancestor", older, newer) is not None


def _keep_local(repo: Repo, local: dict, path: Path, manifest: dict) -> str | None:
    """Why the local index stays (it is newer than the release), or None when the release replaces it."""
    if not local.get("model") or local["model"] != repo.model or local.get("schema") != search.SCHEMA_VERSION:
        return None  # no index, or one this station cannot search with
    lc, rc = local.get("commit") or "", manifest["commit"]
    if lc:
        if lc == rc:
            return f"it was computed from the same commit {rc[:7]}"
        if _is_ancestor(repo, rc, lc):
            return f"it was computed from {lc[:7]}, which already contains {rc[:7]}"
        if _is_ancestor(repo, lc, rc):
            return None
    built = local.get("built") or _mtime_iso(path)
    if built >= manifest["built"]:
        return f"it was computed {built}, after the release ({manifest['built']})"
    return None


def _progress(total: int, log: Callable):
    step = max(total // 10, 1)
    mark = {"next": step}

    def report(n: int) -> None:
        if n >= mark["next"]:
            log(f"  {mb(n)} of {mb(total)}")
            mark["next"] = (n // step + 1) * step
    return report


def _gunzip(archive: Path, dest: Path, expect: dict) -> None:
    h, n, limit = hashlib.sha256(), 0, int(expect["bytes"])
    try:
        with gzip.open(archive, "rb") as gz, open(dest, "wb") as out:
            while chunk := gz.read(CHUNK):
                n += len(chunk)
                if n > limit:
                    raise RegistryError("the archive unpacks to more than its manifest says - nothing installed")
                h.update(chunk)
                out.write(chunk)
    except (OSError, EOFError, zlib.error) as exc:
        raise RegistryError(f"the archive does not unpack ({exc}) - nothing installed") from exc
    if n != limit or h.hexdigest() != expect["sha256"]:
        raise RegistryError("the unpacked index does not match its manifest (size or sha256) - nothing installed")


def _verify_db(path: Path, model: str, manifest: dict) -> None:
    meta = search.read_meta(path)
    if meta.get("model") != model or meta.get("schema") != search.SCHEMA_VERSION:
        raise RegistryError(f"the downloaded index says model {meta.get('model')}, layout {meta.get('schema')} - "
                            "not what its manifest says; nothing installed")
    try:
        n = _count(path)
    except sqlite3.Error as exc:
        raise RegistryError(f"the downloaded index does not open as SQLite ({exc}) - nothing installed") from exc
    if n != manifest["records"]:
        raise RegistryError(f"the downloaded index holds {n} records, its manifest says {manifest['records']} - nothing installed")


def _install(src: Path, dst: Path) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        stale = dst.with_name(dst.name + suffix)
        if stale.exists():
            stale.unlink()  # they belong to the file being replaced; SQLite would apply them to the new one
    try:
        os.replace(src, dst)
    except PermissionError as exc:
        raise RegistryError(f"could not replace {dst} ({exc}) - close what uses the index and try again") from exc


def _next_step(repo: Repo, manifest: dict, same: bool) -> str:
    rc = manifest["commit"]
    if same:
        return f"ingredients/ here is the same as at {rc[:7]} - the index is ready for find"
    refresh = "tools/py tools/registry.py index (embeds only the records whose text changed; needs Ollama)"
    if search.git(repo, "cat-file", "-e", f"{rc}^{{commit}}") is None:
        return (f"commit {rc[:7]} is not in this checkout yet - bring the registry up to date (git pull), "
                f"then refresh the index: {refresh}")
    changed = search.git(repo, "diff", "--name-only", rc, "--", repo.config["paths"]["ingredients"])
    n = len(changed.splitlines()) if changed else 0
    return f"ingredients/ here differs from {rc[:7]} in {n} file(s) - refresh the index: {refresh}"


def fetch(repo: Repo, *, force: bool = False, log: Callable = print, transport=None) -> dict:
    cfg = settings(repo)
    model = repo.model
    transport, releases = _releases(repo, transport, log)
    ours = [r for r in releases if isinstance(r, dict) and not r.get("draft")
            and str(r.get("tag_name") or "").startswith(cfg["tag_prefix"])]
    if not ours:
        raise RegistryError(f"no index has been published at {cfg['repo']} yet - compute it here: "
                            "tools/py tools/registry.py index (about two hours)")
    ours.sort(key=lambda r: str(r.get("published_at") or r.get("created_at") or ""), reverse=True)
    passed, chosen = [], None
    for rel in ours:
        tag = str(rel["tag_name"])
        assets = {a.get("name"): a for a in rel.get("assets") or [] if isinstance(a, dict)}
        if cfg["manifest"] not in assets or cfg["archive"] not in assets:
            passed.append(f"{tag}: files missing")
            continue
        try:
            manifest = json.loads(transport.read(rel, assets[cfg["manifest"]], MANIFEST_MAX).decode("utf-8"))
            check_manifest(manifest)
        except (ValueError, RegistryError) as exc:
            passed.append(f"{tag}: manifest unreadable ({exc})")
            continue
        if manifest["model"] != model or str(manifest.get("schema")) != search.SCHEMA_VERSION:
            passed.append(f"{tag}: {manifest['model']}, layout {manifest.get('schema')}")
            continue
        chosen = rel, assets[cfg["archive"]], manifest
        break
    if chosen is None:
        raise RegistryError(f"no published index is built with {model} in layout {search.SCHEMA_VERSION} "
                            f"({'; '.join(passed[:5])}). Compute it here: tools/py tools/registry.py index "
                            "(about two hours), or ask for one built with this model to be published")
    rel, asset, manifest = chosen
    tag = str(rel["tag_name"])
    log(f"{tag}: {manifest['records']} records, model {model}, computed from commit {manifest['commit'][:7]} "
        f"({manifest['built']}); read through {transport.name}")
    path = repo.path("index")
    if not force:
        keep = _keep_local(repo, search.read_meta(path), path, manifest)
        if keep:
            log(f"kept the local index: {keep}. --force replaces it")
            return {"installed": False, "tag": tag, "reason": keep, "manifest": manifest}
    path.parent.mkdir(parents=True, exist_ok=True)
    work = path.parent / f".fetch-{os.getpid()}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        archive = work / cfg["archive"]
        size = int(manifest["archive"]["bytes"])
        log(f"downloading {cfg['archive']} ({mb(size)}) ...")
        transport.download(rel, asset, archive, size, progress=_progress(size, log))
        got = sha256_file(archive)
        if archive.stat().st_size != size or got != manifest["archive"]["sha256"]:
            raise RegistryError(f"{cfg['archive']} of {tag} does not match its manifest (sha256 {got[:12]}..., "
                                f"expected {manifest['archive']['sha256'][:12]}...) - nothing installed")
        unpacked = work / path.name
        log(f"unpacking and checking ({mb(int(manifest['sqlite']['bytes']))}) ...")
        _gunzip(archive, unpacked, manifest["sqlite"])
        archive.unlink()
        _verify_db(unpacked, model, manifest)
        state = search.checkout_state(repo)
        same = bool(state["tree"]) and state["tree"] == manifest.get("ingredients_tree")
        if same:  # the station's own fingerprint too, so `find` need not ask git
            db = sqlite3.connect(unpacked)
            try:
                db.execute("INSERT OR REPLACE INTO meta VALUES ('files', ?)", (search.files_digest(repo),))
                db.commit()
            finally:
                db.close()
        _install(unpacked, path)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    log(f"installed {path.relative_to(repo.root).as_posix()} from {tag} - computed from commit {manifest['commit']}")
    log(_next_step(repo, manifest, same))
    return {"installed": True, "tag": tag, "manifest": manifest, "current": same}
