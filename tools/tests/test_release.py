"""The index as a release file: publish-index (checks, packing, the gh call) and fetch-index (choice of the
release, checks, atomic install, the local index kept when newer), then `index` on a fetched file. No
network and no gh: the registry is a git checkout with a bare origin in a temporary folder, gh and the
GitHub API are fakes."""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import urllib.error
from pathlib import Path
from unittest import mock

from tools import registry
from tools.ingredients import release, search, sources, store
from tools.ingredients.core import RegistryError, Repo
from tools.tests.helpers import FAKE_MODEL, FakeOllama, RegistryCase

SID = "gh:acme/kit"
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")


def quiet(*_):
    pass


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, env=GIT_ENV, capture_output=True,
                          text=True).stdout.strip()


def record(path: str, kind: str, desc: str) -> dict:
    return {"id": f"{SID}#{path}", "name": path.split("/")[-1], "kind": kind, "description": desc, "source": SID,
            "url": f"https://github.com/acme/kit/tree/main/{path}", "path": path, "added_by": "harvest",
            "harvested": "2026-12-01"}


class FakeGh:
    """Answers `gh auth status`, `gh release view` and `gh release create` (keeping copies of the files)."""

    def __init__(self, logged_in=True, existing=()):
        self.logged_in, self.existing = logged_in, set(existing)
        self.calls: list[list[str]] = []
        self.sent: dict[str, bytes] = {}
        self.tag = self.target = None

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        args = cmd[1:]
        if args[:2] == ["auth", "status"]:
            return subprocess.CompletedProcess(cmd, 0 if self.logged_in else 1, "", "")
        if args[:2] == ["release", "view"]:
            return subprocess.CompletedProcess(cmd, 0 if args[2] in self.existing else 1, "", "release not found")
        if args[:2] == ["release", "create"]:
            self.tag, self.target = args[2], args[args.index("--target") + 1]
            self.sent = {Path(a).name: Path(a).read_bytes() for a in args[3:5]}
            return subprocess.CompletedProcess(cmd, 0, f"https://github.com/x/y/releases/tag/{args[2]}\n", "")
        raise AssertionError(f"unexpected gh call: {cmd}")

    def created(self) -> bool:
        return any(c[1:3] == ["release", "create"] for c in self.calls)


class FakeTransport:
    name = "fake"

    def __init__(self):
        self.list: list[dict] = []
        self.files: dict[tuple[str, str], bytes] = {}

    def add(self, tag: str, files: dict[str, bytes], published_at: str) -> None:
        self.list.append({"tag_name": tag, "draft": False, "published_at": published_at, "assets": [
            {"name": n, "id": i, "size": len(b), "browser_download_url": f"https://github.com/x/y/releases/download/{tag}/{n}"}
            for i, (n, b) in enumerate(files.items())]})
        for n, b in files.items():
            self.files[(tag, n)] = b

    def releases(self):
        return self.list

    def read(self, rel, asset, limit):
        return self.files[(rel["tag_name"], asset["name"])]

    def download(self, rel, asset, dest, limit, progress=None):
        dest.write_bytes(self.files[(rel["tag_name"], asset["name"])])


class ReleaseCase(RegistryCase):
    """A registry that is a git checkout pushed to a bare origin, with an index built from its HEAD."""

    def setUp(self):
        super().setUp()
        self.server = FakeOllama()
        self.use_ollama(self.server)
        sources.add(self.repo, sources.build(self.repo, "https://github.com/acme/kit", "collection", name="Kit",
                                             description="A kit.", kinds=["skill"], access="free", status="harvested"))
        store.write_source(self.repo, SID, [
            record("skills/pdf", "skill", "Fill PDF forms and extract text."),
            record("agents/reviewer.md", "agent", "Reviews code for security problems."),
            record("commands/deploy.md", "command", "Deploys the app to production.")])
        (self.root / ".gitignore").write_text("index/\n.cache/\n", encoding="utf-8")
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "registry")
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))  # HEAD main, whatever init.defaultBranch says
        git(self.root, "remote", "add", "origin", str(self.origin))
        git(self.root, "push", "-q", "origin", "main")
        search.build(self.repo, log=quiet)
        self.index = self.repo.path("index")

    def tearDown(self):
        self.server.close()
        super().tearDown()

    def head(self) -> str:
        return git(self.root, "rev-parse", "HEAD")

    def publish(self, gh=None, **kw):
        gh = gh or FakeGh()
        lines: list[str] = []
        res = release.publish(self.repo, runner=gh, log=lines.append, **kw)
        return res, gh, "\n".join(lines)

    def published(self, published_at="2026-12-06T12:00:00Z") -> tuple[FakeTransport, dict]:
        _, gh, _ = self.publish()
        transport = FakeTransport()
        transport.add(gh.tag, gh.sent, published_at)
        return transport, json.loads(gh.sent["index-manifest.json"])


class PublishTest(ReleaseCase):
    def test_publish_packs_the_index_with_its_manifest(self):
        res, gh, text = self.publish()
        head = self.head()
        self.assertTrue(res["published"])
        self.assertEqual((gh.tag, gh.target), (f"index-20261206-{head[:7]}", head))
        self.assertEqual(sorted(gh.sent), ["index-manifest.json", "ingredients.sqlite.gz"])
        m = json.loads(gh.sent["index-manifest.json"])
        self.assertEqual((m["model"], m["records"], m["commit"], m["dimensions"], m["schema"], m["format"]),
                         (FAKE_MODEL, 3, head, 128, search.SCHEMA_VERSION, 1))
        self.assertEqual(m["ingredients_tree"], git(self.root, "rev-parse", "HEAD:ingredients"))
        archive = gh.sent["ingredients.sqlite.gz"]
        self.assertEqual((m["archive"]["sha256"], m["archive"]["bytes"]), (hashlib.sha256(archive).hexdigest(), len(archive)))
        unpacked = gzip.decompress(archive)
        self.assertEqual(m["sqlite"]["sha256"], hashlib.sha256(unpacked).hexdigest())
        copy = self.tmp / "copy.sqlite"
        copy.write_bytes(unpacked)
        meta = search.read_meta(copy)
        self.assertEqual((meta["commit"], meta["model"]), (head, FAKE_MODEL))
        self.assertNotIn("files", meta)                          # the publisher's file times mean nothing elsewhere
        self.assertFalse((self.index.parent / ".publish").exists())
        self.assertIn("ok    nothing uncommitted", text)

    def test_refuses_a_stale_index_uncommitted_changes_and_a_commit_not_on_origin(self):
        store.set_curated(self.repo, f"{SID}#skills/pdf", summary="Merge spreadsheets.")
        with self.assertRaises(RegistryError) as ctx:
            self.publish()
        self.assertIn("2 check(s) failed", str(ctx.exception))
        # a dry run says the same, packs and shows what it would send - and sends nothing
        res, gh, text = self.publish(dry_run=True)
        self.assertFalse(gh.created())
        self.assertEqual(len(res["problems"]), 2)
        self.assertIn("older than ingredients/", text)
        self.assertIn("uncommitted changes (ingredients/gh/acme/kit.jsonl)", text)
        self.assertIn("dry run - nothing sent. Would run:", text)
        self.assertIn("gh release create index-20261206-", text)
        self.assertIn("index/.publish/ingredients.sqlite.gz", text)
        self.assertFalse((self.index.parent / ".publish").exists())

        git(self.root, "commit", "-q", "-am", "summary")
        search.build(self.repo, log=quiet)
        res, gh, text = self.publish(dry_run=True)
        self.assertEqual(len(res["problems"]), 1)
        self.assertIn(f"HEAD {self.head()[:7]} is not on origin", text)
        git(self.root, "push", "-q", "origin", "main")
        res, gh, _ = self.publish()
        self.assertTrue(res["published"])

    def test_refuses_without_gh_login_or_when_the_tag_exists(self):
        _, _, text = self.publish(gh=FakeGh(logged_in=False), dry_run=True)
        self.assertIn("gh is not logged in", text)
        tag = f"index-20261206-{self.head()[:7]}"
        with self.assertRaises(RegistryError):
            self.publish(gh=FakeGh(existing=[tag]))

    def test_cli_dry_run_exit_code(self):
        buf = io.StringIO()
        with mock.patch.object(release, "RUNNER", FakeGh()), contextlib.redirect_stdout(buf):
            code = registry.main(["publish-index", "--dry-run"])
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("dry run - nothing sent", buf.getvalue())


class FetchTest(ReleaseCase):
    def test_fetch_installs_the_release_and_find_needs_nothing_else(self):
        transport, m = self.published()
        self.index.unlink()
        lines: list[str] = []
        res = release.fetch(self.repo, transport=transport, log=lines.append)
        self.assertEqual((res["installed"], res["current"]), (True, True))
        self.assertIn(f"computed from commit {m['commit']}", "\n".join(lines))
        self.assertIn("ready for find", "\n".join(lines))
        meta = search.read_meta(self.index)
        self.assertEqual(meta["files"], search.files_digest(self.repo))
        results, warnings = search.find(self.repo, "fill pdf forms")
        self.assertEqual((warnings, results[0]["id"]), ([], f"{SID}#skills/pdf"))

    def test_the_local_index_stays_when_newer_unless_force(self):
        transport, m = self.published()
        res = release.fetch(self.repo, transport=transport, log=quiet)       # the same commit: kept
        self.assertFalse(res["installed"])
        self.assertIn("same commit", res["reason"])
        store.set_curated(self.repo, f"{SID}#skills/pdf", summary="Merge spreadsheets.")
        git(self.root, "commit", "-q", "-am", "summary")
        search.build(self.repo, log=quiet)                                    # computed from a later commit
        res = release.fetch(self.repo, transport=transport, log=quiet)
        self.assertIn("already contains", res["reason"])
        res = release.fetch(self.repo, transport=transport, log=quiet, force=True)
        self.assertEqual((res["installed"], res["current"]), (True, False))
        self.assertEqual(search.read_meta(self.index)["commit"], m["commit"])
        _, warnings = search.find(self.repo, "pdf")
        self.assertTrue(warnings)                                             # the release is older than ingredients/

    def test_newest_release_of_this_model_and_checked_bytes(self):
        transport, m = self.published()
        other = dict(m, model="other-model:tag")
        transport.add("index-20261207-aaaaaaa", {"ingredients.sqlite.gz": transport.files[(m["tag"], "ingredients.sqlite.gz")],
                                                 "index-manifest.json": json.dumps(other).encode()}, "2026-12-07T09:00:00Z")
        self.index.unlink()
        lines: list[str] = []
        res = release.fetch(self.repo, transport=transport, log=lines.append)
        self.assertEqual(res["tag"], m["tag"])                               # the newer one is of another model

        bad = transport.files[(m["tag"], "ingredients.sqlite.gz")][:-10] + b"0123456789"
        broken = FakeTransport()
        broken.add("index-20261208-bbbbbbb", {"ingredients.sqlite.gz": bad,
                                              "index-manifest.json": json.dumps(dict(m, tag="x")).encode()},
                   "2026-12-08T09:00:00Z")
        before = self.index.read_bytes()
        with self.assertRaises(RegistryError) as ctx:
            release.fetch(self.repo, transport=broken, log=quiet, force=True)
        self.assertIn("does not match its manifest", str(ctx.exception))
        self.assertEqual(self.index.read_bytes(), before)                     # nothing installed
        self.assertEqual([p.name for p in self.index.parent.iterdir()], [self.index.name])

        only_other = FakeTransport()
        only_other.list = [r for r in transport.list if r["tag_name"].endswith("aaaaaaa")]
        only_other.files = transport.files
        with self.assertRaises(RegistryError) as ctx:
            release.fetch(self.repo, transport=only_other, log=quiet)
        self.assertIn("other-model:tag", str(ctx.exception))
        with self.assertRaises(RegistryError) as ctx:
            release.fetch(self.repo, transport=FakeTransport(), log=quiet)
        self.assertIn("no index has been published", str(ctx.exception))

    def test_another_station_fetches_and_index_embeds_only_what_changed(self):
        """A fresh clone - other file times, no embedding cache - takes the release as current, and `index`
        then embeds one changed record, not the whole registry."""
        transport, m = self.published()
        station = self.tmp / "station2"
        git(self.tmp, "clone", "-q", str(self.origin), str(station))
        repo2 = Repo.open(station)
        self.assertFalse(repo2.path("index").exists())
        res = release.fetch(repo2, transport=transport, log=quiet)
        self.assertTrue(res["current"])
        _, warnings = search.find(repo2, "deploys the app")
        self.assertEqual(warnings, [])
        os.utime(station / "ingredients/gh/acme/kit.jsonl", (1, 1))           # touched, same content: still current
        _, warnings = search.find(repo2, "deploys the app")
        self.assertEqual(warnings, [])
        store.set_curated(repo2, f"{SID}#skills/pdf", summary="Merge spreadsheets.")
        _, warnings = search.find(repo2, "pdf")
        self.assertTrue(warnings)
        before = self.server.embedded
        built = search.build(repo2, log=quiet)
        self.assertEqual((built["embedded"], built["records"]), (1, 3))
        self.assertEqual(self.server.embedded - before, 1)                     # the other vectors came with the file
        results, warnings = search.find(repo2, "merge spreadsheets")
        self.assertEqual((warnings, results[0]["id"]), ([], f"{SID}#skills/pdf"))

    def test_an_index_without_a_commit_is_judged_by_its_time(self):
        """An index computed before indexes named their commit: newer than the release by time - kept."""
        transport, m = self.published()
        db = sqlite3.connect(self.index)
        db.execute("DELETE FROM meta WHERE key IN ('commit', 'built')")
        db.commit()
        db.close()
        os.utime(self.index, (2_000_000_000, 2_000_000_000))                  # 2033: after the release
        self.assertIn("after the release", release.fetch(self.repo, transport=transport, log=quiet)["reason"])
        os.utime(self.index, (1_000_000_000, 1_000_000_000))                  # 2001: before it
        self.assertTrue(release.fetch(self.repo, transport=transport, log=quiet)["installed"])

    def test_find_without_an_index_points_at_fetch_index(self):
        self.index.unlink()
        with self.assertRaises(RegistryError) as ctx:
            search.find(self.repo, "pdf")
        self.assertIn("fetch-index", str(ctx.exception))


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class TransportTest(RegistryCase):
    def test_public_api_without_a_key(self):
        rel = [{"tag_name": "index-1", "assets": [{"name": "a", "browser_download_url": "https://github.com/x/a"}]}]
        asked = []

        def opener(req, timeout):
            asked.append((req.full_url, req.get_header("Accept"), req.get_header("User-agent"), req.get_header("Authorization")))
            if req.full_url.endswith("per_page=100"):
                return Response(json.dumps(rel).encode())
            return Response(b"x" * 3000)
        t = release.HttpTransport(self.repo, opener=opener)
        self.assertEqual(t.releases(), rel)
        self.assertEqual(asked[0][0], "https://api.github.com/repos/200iqlabs/agentic-ingredients/releases?per_page=100")
        self.assertEqual((asked[0][2], asked[0][3]), ("agentic-ingredients-registry/0.1", None))
        dest = self.tmp / "a.bin"
        seen = []
        t.download(rel[0], rel[0]["assets"][0], dest, 3000, progress=seen.append)
        self.assertEqual((dest.stat().st_size, seen[-1]), (3000, 3000))
        with self.assertRaises(RegistryError):
            t.download(rel[0], rel[0]["assets"][0], dest, 100)                  # larger than the manifest says
        with self.assertRaises(RegistryError):
            t.read(rel[0], rel[0]["assets"][0], 100)

        def limited(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 403, "rate limit", {}, None)
        with self.assertRaises(RegistryError) as ctx:
            release.HttpTransport(self.repo, opener=limited).releases()
        self.assertIn("60 requests", str(ctx.exception))

    def test_gh_and_the_fallback_without_it(self):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            if cmd[1] == "api":
                return subprocess.CompletedProcess(cmd, 0, b'[{"tag_name": "index-1"}]', b"")
            Path(cmd[cmd.index("--output") + 1]).write_bytes(b"abc")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        t = release.GhTransport(self.repo, runner=runner)
        self.assertEqual(t.releases(), [{"tag_name": "index-1"}])
        t.download({"tag_name": "index-1"}, {"name": "ingredients.sqlite.gz"}, self.tmp / "g.gz", 10)
        self.assertEqual(calls[-1][:3], ["gh", "release", "download"])
        self.assertIn("--clobber", calls[-1])

        def not_logged_in(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 4, b"", b"To get started with GitHub CLI, please run: gh auth login")
        lines = []
        with mock.patch.object(release, "RUNNER", not_logged_in), \
                mock.patch.object(release.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(release.urllib.request, "urlopen", lambda req, timeout: Response(b"[]")):
            transport, rels = release._releases(self.repo, None, lines.append)
        self.assertEqual((transport.name, rels), ("the public GitHub API", []))
        self.assertIn("gh did not answer", lines[0])
