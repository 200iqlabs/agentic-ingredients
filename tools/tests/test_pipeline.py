"""Harvest -> dedupe -> classify -> views -> validate -> index -> find, on a fake upstream and a fake Ollama."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import unittest

from tools import registry
from tools.ingredients import classify, dedupe, harvest, layouts, search, sources, store, validate, views
from tools.ingredients.core import RegistryError, read_jsonl, write_jsonl
from tools.tests.helpers import (FAKE_MODEL, HOSTILE_FILES, LONG_SKILL, FakeOllama, RegistryCase,
                                 make_hostile_upstream, make_upstream)

SID = "gh:acme/kit"


def no_meta(_):
    return {"stars": 7, "license": "Apache-2.0"}


class HarvestCase(RegistryCase):
    def setUp(self):
        super().setUp()
        self.upstream = make_upstream(self.tmp)
        sources.add(self.repo, sources.build(self.repo, "https://github.com/acme/kit", "collection",
                                             name="Kit", description="A kit.", kinds=["skill"], access="free",
                                             status="queued"))

    def run_harvest(self):
        return harvest.harvest(self.repo, SID, clone_url=str(self.upstream), meta=no_meta, log=lambda *_: None)

    def records(self):
        return {r["id"]: r for r in store.load_source(self.repo, SID)}


class HarvestTest(HarvestCase):
    def test_the_clone_has_no_checkout_and_its_commit_lists_files_without_links(self):
        dest = self.tmp / "clone"
        harvest.clone(str(self.upstream), dest, 60, self.root)
        self.assertEqual([p.name for p in dest.iterdir()], [".git"])   # nothing of the repository on disk
        with harvest.CommitFiles(dest, 60, self.root) as files:
            self.assertEqual(files.links, {"commands/leak.md"})
            self.assertNotIn("commands/leak.md", files.paths())
            self.assertIn("skills/pdf/SKILL.md", files.paths())
            self.assertTrue(files.is_dir("plugins/review"))
            self.assertFalse(files.is_dir("plugins/review/commands/review.md"))
            self.assertIn("Fill in PDF forms", files.read("skills/pdf/SKILL.md", 10_000))
            self.assertIsNone(files.read("big/agents/huge.md", 10_000))   # above the size limit: never read
            self.assertIsNone(files.read("no/such/file.md", 10_000))
            files._cat.kill()
            files._cat.wait()
            with self.assertRaises(RegistryError):   # a reader that died stops the harvest, drops nothing quietly
                files.read("plugins/review/commands/review.md", 10_000)
        empty = self.tmp / "empty"
        subprocess.run(["git", "init", "-q", "-b", "main", str(empty)], check=True, capture_output=True)
        harvest.clone(str(empty), self.tmp / "empty-clone", 60, self.root)   # no commit yet: no files
        with harvest.CommitFiles(self.tmp / "empty-clone", 60, self.root) as files:
            self.assertEqual(files.paths(), [])

    def test_a_commit_reads_like_the_folder_it_was_made_from(self):
        dest = self.tmp / "clone"
        harvest.clone(str(self.upstream), dest, 60, self.root)
        limits = self.repo.config["limits"]
        from_folder = layouts.scan(self.upstream, limits)
        with harvest.CommitFiles(dest, 60, self.root) as files:
            from_commit = layouts.scan(files, limits)
        self.assertEqual(from_commit.records, from_folder.records)
        self.assertEqual((from_commit.leads, from_commit.members), (from_folder.leads, from_folder.members))
        self.assertEqual(layouts.tree_order(["b/x.md", "a.md", "b.md", "a/z.md", "node_modules/m.md", "a/b/y.md"]),
                         ["a.md", "b.md", "a/z.md", "a/b/y.md", "b/x.md"])   # files first, then folders

    def test_recognises_layouts(self):
        res = self.run_harvest()
        recs = self.records()
        kinds = {i.split("#", 1)[1]: r["kind"] for i, r in recs.items()}
        self.assertEqual(kinds, {
            "skills/pdf": "skill",
            "plugins/review": "plugin",
            "plugins/review/agents/security-reviewer.md": "agent",
            "plugins/review/commands/review.md": "command",
            "plugins/review/skills/checklist": "skill",
            "plugins/review/hooks/hooks.json": "hook",
            "plugins/review/.mcp.json": "mcp-server",
        })
        plugin = recs[f"{SID}#plugins/review"]
        self.assertEqual(plugin["name"], "review-kit")
        self.assertEqual(plugin["contains"], {"agent": 1, "command": 1, "hook": 1, "mcp-server": 1, "skill": 1})
        self.assertEqual(recs[f"{SID}#plugins/review/agents/security-reviewer.md"]["part_of"], f"{SID}#plugins/review")
        self.assertEqual(recs[f"{SID}#plugins/review/skills/checklist"]["description"], "Review checklist: broken: yaml: here")
        self.assertEqual(recs[f"{SID}#plugins/review/commands/review.md"]["description"], "Run a code review of the diff.")
        self.assertEqual(recs[f"{SID}#skills/pdf"]["popularity"]["stars"], 7)
        self.assertEqual(recs[f"{SID}#skills/pdf"]["license"], "Apache-2.0")
        self.assertEqual(res["leads"], 1)
        lead = sources.get(self.repo, "gh:other/plugin")
        self.assertEqual(lead["status"], "discovered")
        self.assertEqual(lead["discovered"]["via"], SID)
        src = sources.get(self.repo, SID)
        self.assertEqual(src["status"], "harvested")
        self.assertEqual(src["scans"][-1]["found"], 7)
        self.assertEqual(src["leads_to"], ["gh:other/plugin"])

    def test_never_reads_links_or_big_files(self):
        self.run_harvest()
        text = (self.root / "ingredients/gh/acme/kit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("must never be read", text)
        self.assertNotIn("huge", text)

    def test_curated_fields_survive_reharvest_and_gone_items_are_marked(self):
        self.run_harvest()
        store.set_curated(self.repo, f"{SID}#skills/pdf", summary="Ours.", tags=["pdf"])
        store.set_curated(self.repo, f"{SID}#plugins/review/commands/review.md",
                          review={"status": "tried", "note": "", "by": "t", "on": "2026-12-06"})
        (self.upstream / "plugins/review/commands/review.md").unlink()
        import subprocess
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        subprocess.run(["git", "commit", "-qam", "rm"], cwd=self.upstream, check=True, env=env)
        self.run_harvest()
        recs = self.records()
        self.assertEqual(recs[f"{SID}#skills/pdf"]["summary"], "Ours.")
        self.assertEqual(recs[f"{SID}#skills/pdf"]["tags"], ["pdf"])
        self.assertEqual(recs[f"{SID}#plugins/review/commands/review.md"]["removed"], "2026-12-06")
        self.assertEqual(len(sources.get(self.repo, SID)["scans"]), 2)
        self.assertEqual(validate.validate(self.repo, check_views=False), [])


class HostileRepositoryTest(RegistryCase):
    """A source Windows cannot check out - a path over 260 characters, names `aux`, `con` and `a:b`, pairs
    of names that differ only in case - is harvested from its commit: every station, Windows included,
    gets one record per file, as on Linux."""
    HSID = "gh:acme/hostile"
    EXPECTED = {   # record path -> (kind, name)
        LONG_SKILL: ("skill", "deep"),
        "skills/aux": ("skill", "aux"),
        "skills/Pdf": ("skill", "pdf-upper"),
        "skills/pdf": ("skill", "pdf-lower"),
        "agents/con.md": ("agent", "con"),
        "agents/review:strict.md": ("agent", "review-strict"),
        "agents/Helper.md": ("agent", "helper-upper"),
        "agents/helper.md": ("agent", "helper-lower"),
    }

    def setUp(self):
        super().setUp()
        self.upstream = make_hostile_upstream(self.tmp)
        sources.add(self.repo, sources.build(self.repo, "https://github.com/acme/hostile", "collection",
                                             name="Hostile", description="Paths Windows cannot check out.",
                                             kinds=["skill"], access="free", status="queued"))

    def test_the_fixture_has_what_windows_cannot_check_out(self):
        self.assertGreater(len(f"{LONG_SKILL}/SKILL.md"), 260)
        self.assertEqual(len(HOSTILE_FILES), 8)

    @unittest.skipUnless(os.name == "nt", "the checkout fails only on Windows")
    def test_a_plain_clone_fails_on_windows(self):
        res = subprocess.run(["git", "-c", "core.longpaths=false", "clone", "-q", str(self.upstream),
                              str(self.tmp / "checkout")], capture_output=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("invalid path", res.stderr.decode("utf-8", "replace"))

    def test_every_file_becomes_its_own_record_as_on_linux(self):
        res = harvest.harvest(self.repo, self.HSID, clone_url=str(self.upstream), meta=lambda _: {},
                              log=lambda *_: None)
        recs = {r["id"].split("#", 1)[1]: r for r in store.load_source(self.repo, self.HSID)}
        self.assertEqual({p: (r["kind"], r["name"]) for p, r in recs.items()}, self.EXPECTED)
        for path, rec in recs.items():   # each record carries its own file's text, not its case twin's
            text = next(t for p, t in HOSTILE_FILES.items() if p == path or p == f"{path}/SKILL.md")
            self.assertIn(rec["description"], text)
        self.assertEqual(recs[LONG_SKILL]["url"], f"https://github.com/acme/hostile/tree/main/{LONG_SKILL}")
        self.assertEqual(recs["agents/review:strict.md"]["url"],   # a colon in a name, not a marketplace plugin
                         "https://github.com/acme/hostile/blob/main/agents/review:strict.md")
        self.assertEqual(harvest.url_for("https://github.com/a/b", "main", ".claude-plugin/marketplace.json:kit", False),
                         "https://github.com/a/b/blob/main/.claude-plugin/marketplace.json")
        self.assertEqual((res["found"], res["status"]), (8, "harvested"))
        clone = self.repo.path("clones") / "acme__hostile"
        self.assertEqual([p.name for p in clone.iterdir()], [".git"])   # nothing written outside .git
        self.assertEqual(validate.validate(self.repo, check_views=False), [])


class DedupeValidateViewsTest(HarvestCase):
    def test_dedupe_marks_copy_and_validate_catches_errors(self):
        self.run_harvest()
        recs = store.load_source(self.repo, SID)
        pdf = next(r for r in recs if r["id"].endswith("#skills/pdf"))
        copy = dict(pdf, id=f"{SID}#vendor/pdf", path="vendor/pdf", popularity={"stars": 1, "as_of": "2026-12-06"})
        store.write_source(self.repo, SID, [r for r in recs] + [copy])
        res = dedupe.dedupe(self.repo)
        self.assertEqual(res["copies"], 1)
        self.assertEqual(self_get(self.repo, f"{SID}#vendor/pdf")["duplicate_of"], f"{SID}#skills/pdf")

        views.write(self.repo)
        self.assertEqual(validate.validate(self.repo), [])
        self.assertTrue((self.root / "LEDGER.md").exists())
        self.assertTrue((self.root / "catalog/kinds/skill.md").exists())

        # copies inside the same repository: the canonical path is the original, whatever the id order
        recs = [r for r in store.load_source(self.repo, SID) if r["id"] != f"{SID}#vendor/pdf"]
        pdf = next(r for r in recs if r["id"].endswith("#skills/pdf"))
        same = {"popularity": {"stars": 7, "as_of": "2026-12-06"}}
        extra = [dict(pdf, id=f"{SID}#{p}", path=p, **same) for p in
                 (".claude/skills/pdf", "backup/skills/pdf", "skills-old/pdf")]
        extra.append(dict(pdf, id=f"{SID}#plugins/review/skills/pdf", path="plugins/review/skills/pdf",
                          part_of=f"{SID}#plugins/review", **same))
        store.write_source(self.repo, SID, recs + extra)
        dedupe.dedupe(self.repo)
        for p in (".claude/skills/pdf", "backup/skills/pdf", "skills-old/pdf", "plugins/review/skills/pdf"):
            self.assertEqual(self_get(self.repo, f"{SID}#{p}")["duplicate_of"], f"{SID}#skills/pdf", p)
        self.assertNotIn("duplicate_of", self_get(self.repo, f"{SID}#skills/pdf"))
        # without the top-level folder: the plugin's copy beats the harness copy and the backup
        store.write_source(self.repo, SID, [r for r in store.load_source(self.repo, SID) if r["id"] != pdf["id"]])
        dedupe.dedupe(self.repo)
        for p in (".claude/skills/pdf", "backup/skills/pdf", "skills-old/pdf"):
            self.assertEqual(self_get(self.repo, f"{SID}#{p}")["duplicate_of"], f"{SID}#plugins/review/skills/pdf", p)
        views.write(self.repo)

        (self.root / "LEDGER.md").write_text("edited by hand\n", encoding="utf-8")
        recs = store.load_source(self.repo, SID)
        recs[0]["kind"] = "gadget"
        recs[1]["part_of"] = f"{SID}#nowhere"
        path = self.root / "ingredients/gh/acme/kit.jsonl"
        write_jsonl(path, [{k: v for k, v in r.items()} for r in recs])
        errs = "\n".join(validate.validate(self.repo))
        self.assertIn("kind 'gadget' not in taxonomy", errs)
        self.assertIn("does not resolve", errs)
        self.assertIn("LEDGER.md", errs)


def self_get(repo, iid):
    return next(r for r in store.load_all(repo) if r["id"] == iid)


class ClassifyPickTest(unittest.TestCase):
    """A second or third domain needs a clear similarity of its own: close to the best AND high enough."""

    NAMES = ["content-writing", "marketing", "industry-specific", "software-engineering", "design-ux"]

    def pick(self, scores):
        import numpy as np
        return classify.pick(np.array(scores), self.NAMES, margin=0.01, max_domains=3, min_score=0.62)

    def test_close_and_strong_second_is_kept(self):
        # scores shaped like "copywriting" in the 2026-12-07 sample
        self.assertEqual(self.pick([0.670, 0.665, 0.623, 0.60, 0.59]), ["content-writing", "marketing"])

    def test_near_tie_of_weak_scores_gives_one_domain(self):
        # shaped like "dropbox": everything close, nothing clearly similar
        self.assertEqual(self.pick([0.548, 0.540, 0.560, 0.562, 0.560]), ["software-engineering"])

    def test_strong_but_distant_second_is_dropped_and_third_needs_both(self):
        self.assertEqual(self.pick([0.640, 0.628, 0.635, 0.50, 0.50]), ["content-writing", "industry-specific"])
        self.assertEqual(self.pick([0.700, 0.660, 0.650, 0.50, 0.50]), ["content-writing"])

    def test_config_carries_both_thresholds(self):
        from tools.ingredients.core import Repo
        cfg = Repo.open().config["classify"]
        self.assertGreater(cfg["secondary_min_score"], 0)
        self.assertGreater(cfg["secondary_margin"], 0)


class SearchTest(HarvestCase):
    def setUp(self):
        super().setUp()
        self.server = FakeOllama()
        self.use_ollama(self.server)
        self.run_harvest()

    def tearDown(self):
        self.server.close()
        super().tearDown()

    def test_classify_index_find(self):
        res = classify.classify(self.repo, log=lambda *_: None)
        self.assertEqual(res["classified"], 8)  # 7 in the kit + 1 plugin stub in gh:other/plugin
        pdf = self_get(self.repo, f"{SID}#skills/pdf")
        self.assertEqual(pdf["domains_by"], "auto")
        self.assertIn("documents-office", pdf["domains"])

        built = search.build(self.repo, log=lambda *_: None)
        self.assertEqual(built["embedded"], 8)
        again = search.build(self.repo, log=lambda *_: None)
        self.assertEqual(again["embedded"], 0)

        results, warnings = search.find(self.repo, "fill PDF forms")
        self.assertEqual(warnings, [])
        self.assertEqual(results[0]["id"], f"{SID}#skills/pdf")
        only_agents, _ = search.find(self.repo, "security review of code", kind="agent")
        self.assertEqual([r["kind"] for r in only_agents], ["agent"])

        store.set_curated(self.repo, f"{SID}#skills/pdf", summary="Merge spreadsheets.")
        _, warnings = search.find(self.repo, "pdf")
        self.assertTrue(warnings)
        self.assertEqual(search.build(self.repo, log=lambda *_: None)["embedded"], 1)

    def test_refuses_other_model_and_names_missing_model(self):
        search.build(self.repo, log=lambda *_: None)
        os.environ["INGREDIENTS_EMBED_MODEL"] = "other:tag"
        with self.assertRaises(RegistryError) as ctx:
            search.find(self.repo, "pdf")
        self.assertIn("never compared", str(ctx.exception))
        with self.assertRaises(RegistryError) as ctx:
            search.build(self.repo, log=lambda *_: None)
        self.assertIn("ollama pull other:tag", str(ctx.exception))


class CliTest(HarvestCase):
    def cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = registry.main(list(argv))
        return code, buf.getvalue()

    def test_commands_end_to_end(self):
        code, out = self.cli("source", "add", "--url", "https://example.com/list", "--type", "awesome-list",
                             "--name", "List", "--description", "Links.", "--kinds", "skill",
                             "--access", "free", "--via", "known")
        self.assertEqual(code, 0, out)
        code, out = self.cli("source", "list", "--status", "queued")
        self.assertIn(SID, out)
        code, out = self.cli("search-log", "add", "--engine", "github", "--query", "claude skills",
                             "--purpose", "test", "--by", "test", "--reviewed", "5")
        self.assertEqual(code, 0, out)
        code, out = self.cli("search-log", "seen", "skills for claude")
        self.assertIn("claude skills", out)
        harvest_res = harvest.harvest(self.repo, SID, clone_url=str(self.upstream), meta=no_meta, log=lambda *_: None)
        self.assertEqual(harvest_res["found"], 7)
        code, out = self.cli("ingredient", "set", f"{SID}#skills/pdf", "--domains", "documents-office",
                             "--tags", "pdf,forms", "--review", "reviewed", "--by", "test")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cli("dedupe")[0], 0)
        self.assertEqual(self.cli("views")[0], 0)
        code, out = self.cli("validate")
        self.assertEqual((code, out.strip().splitlines()[-1]), (0, "valid"))
        code, out = self.cli("source", "set", SID, "--status", "dead")
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
