"""Unusual layouts, per-source rules, imported wholes, renames, robust imports, views at scale."""
from __future__ import annotations

import json
import os
import subprocess

from tools.ingredients import harvest, layouts, search, searchlog, sources, store, validate, views
from tools.ingredients.core import dump_yaml, load_yaml, write_jsonl
from tools.tests.helpers import FakeOllama, RegistryCase, write

SID = "gh:acme/zoo"
ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
LONG = " ".join(["Detailed instructions for the agent."] * 10)


def skill(name, desc="Does a thing."):
    return f"---\nname: {name}\ndescription: {desc}\n---\n{LONG}\n"


def commit(repo_dir):
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "x"]):
        subprocess.run(cmd, cwd=repo_dir, check=True, env=ENV, capture_output=True)


def make_zoo(base):
    up = base / "zoo"
    files = {
        "skills/pdf/SKILL.md": skill("pdf", "Fill PDF forms."),
        "docs/ja-JP/skills/pdf/SKILL.md": skill("pdf", "翻訳"),
        "skills-i18n/de/pdf/SKILL.md": skill("pdf", "Übersetzt"),
        ".codex/skills/pdf/SKILL.md": skill("pdf", "Codex build"),
        "dist/cursor/skills/pdf/SKILL.md": skill("pdf", "Cursor build"),
        ".agents/skills/only-here/SKILL.md": skill("only-here"),
        "Security/Big-One/skill.md": skill("big-one"),
        "tests/fixtures/skills/sample/SKILL.md": skill("sample"),
        ".github/agents/planner.agent.md": "---\nname: planner\ndescription: Plans work.\n---\nbody\n",
        "instructions/python.instructions.md": "---\ndescription: Python style.\n---\nUse types.\n",
        "prompts/release.prompt.md": "---\ndescription: Write release notes.\n---\nbody\n",
        "rules-mdc/react.mdc": "---\ndescription: React rules\n---\nUse hooks.\n",
        "rules/nextjs/.cursorrules": "You are an expert in Next.js.\n",
        "categories/01-core/api-designer.toml": 'name = "api-designer"\ndescription = "Designs APIs."\n'
                                                'developer_instructions = """Design carefully."""\n',
        "commands/build.toml": 'description = "Build it."\nprompt = "Build the project"\n',
        "pyproject.toml": '[project]\nname = "x"\n',
        "plugins/kit/.claude-plugin/plugin.json": json.dumps({"name": "kit", "description": "A kit."}),
        "plugins/kit/gemini-extension.json": json.dumps({"name": "kit", "version": "1"}),
        "plugins/kit/.codex-plugin/plugin.json": json.dumps({"name": "kit"}),
        "plugins/kit/skills/tool/SKILL.md": skill("tool"),
        "engineering/backend-architect.md": "---\nname: Backend Architect\ndescription: Designs backends.\n---\nbody\n",
        "engineering/README.md": "# Engineering\n",
        "examples/demo/SKILL.md": skill("demo"),
        "package.json": json.dumps({"name": "zoo", "scripts": {}}),
        "plugin.json": json.dumps({"name": "zoo-pkg", "main": "index.js"}),
    }
    for rel, text in files.items():
        write(up / rel, text)
    commit(up)
    return up


def meta(full_name=None):
    def fetch(_):
        out = {"stars": 3, "license": "MIT"}
        if full_name:
            out["full_name"] = full_name
        return out
    return fetch


class ZooCase(RegistryCase):
    def setUp(self):
        super().setUp()
        self.up = make_zoo(self.tmp)
        sources.add(self.repo, sources.build(self.repo, "https://github.com/acme/zoo", "collection", name="Zoo",
                                             description="Many layouts.", kinds=["skill"], access="free",
                                             status="queued", size="~8 SKILL.md (2026-12-06)"))

    def run_harvest(self, sid=SID, full_name=None):
        return harvest.harvest(self.repo, sid, clone_url=str(self.up), meta=meta(full_name), log=lambda *_: None)

    def recs(self, sid=SID):
        return {r["id"].split("#", 1)[1]: r for r in store.load_source(self.repo, sid)}


class LayoutTest(ZooCase):
    def test_general_layouts(self):
        res = self.run_harvest()
        recs = self.recs()
        self.assertEqual(recs["skills/pdf"]["platforms"], ["agent-skills", "codex", "cursor"])
        self.assertNotIn("docs/ja-JP/skills/pdf", recs)
        self.assertNotIn(".codex/skills/pdf", recs)
        self.assertNotIn("tests/fixtures/skills/sample", recs)
        self.assertEqual(recs[".agents/skills/only-here"]["platforms"], ["agent-skills", "codex"])
        self.assertEqual(recs["Security/Big-One"]["kind"], "skill")
        self.assertEqual((recs[".github/agents/planner.agent.md"]["kind"], recs[".github/agents/planner.agent.md"]["platforms"]),
                         ("agent", ["copilot"]))
        self.assertEqual(recs["instructions/python.instructions.md"]["kind"], "template")
        self.assertEqual(recs["prompts/release.prompt.md"]["kind"], "command")
        self.assertEqual(recs["rules-mdc/react.mdc"]["platforms"], ["cursor"])
        self.assertEqual(recs["rules/nextjs/.cursorrules"]["name"], "nextjs")
        self.assertEqual((recs["categories/01-core/api-designer.toml"]["kind"],
                          recs["categories/01-core/api-designer.toml"]["platforms"]), ("agent", ["codex"]))
        self.assertEqual(recs["commands/build.toml"]["platforms"], ["gemini-cli"])
        self.assertNotIn("pyproject.toml", recs)
        self.assertNotIn("/", recs)  # a package.json-style plugin.json is not a plugin
        self.assertEqual(sorted(recs["plugins/kit"]["platforms"]), ["claude-code", "codex", "gemini-cli"])
        self.assertEqual(recs["plugins/kit/skills/tool"]["part_of"], f"{SID}#plugins/kit")
        self.assertNotIn("engineering/backend-architect.md", recs)  # needs a rule: no agents/ folder
        self.assertEqual(res["translations"], 2)
        self.assertEqual(res["copies_merged"], 2)
        self.assertEqual(sources.get(self.repo, SID)["size"], "~8 SKILL.md (2026-12-06)")  # research size kept

    def test_rules_from_the_source_record(self):
        sources.set_fields(self.repo, SID, {"harvest_rules": {"agents": ["*/*.md"], "exclude": ["examples/**"],
                                                               "note": "departments are top-level folders"}})
        self.run_harvest()
        recs = self.recs()
        self.assertEqual(recs["engineering/backend-architect.md"]["kind"], "agent")
        self.assertNotIn("engineering/README.md", recs)
        self.assertNotIn("examples/demo", recs)
        with self.assertRaises(Exception):
            sources.set_fields(self.repo, SID, {"harvest_rules": {"agentz": ["x"]}})

    def test_imported_wholes_survive_and_contain_items(self):
        path = self.tmp / "imp.jsonl"
        rows = [{"id": f"{SID}#/", "name": "Zoo OS", "kind": "system", "description": "Whole system.",
                 "url": "https://github.com/acme/zoo"},
                {"id": f"{SID}#engineering", "name": "Engineering", "kind": "team", "description": "Department.",
                 "url": "https://github.com/acme/zoo/tree/main/engineering"}]
        write(path, "".join(json.dumps(r) + "\n" for r in rows))
        store.import_file(self.repo, path, lambda s: sources.exists(self.repo, s))
        sources.set_fields(self.repo, SID, {"harvest_rules": {"agents": ["engineering/*.md"]}})
        self.run_harvest()
        recs = self.recs()
        self.assertEqual(recs["/"]["name"], "Zoo OS")
        self.assertEqual(recs["/"]["added_by"], "import")
        self.assertEqual(recs["engineering/backend-architect.md"]["part_of"], f"{SID}#engineering")
        self.assertEqual(recs["skills/pdf"]["part_of"], f"{SID}#/")
        self.assertEqual(recs["plugins/kit/skills/tool"]["part_of"], f"{SID}#plugins/kit")
        self.assertEqual(recs["plugins/kit"]["part_of"], f"{SID}#/")
        self.assertEqual(recs["engineering"]["contains"], {"agent": 1})
        self.assertEqual(recs["engineering"]["part_of"], f"{SID}#/")
        self.run_harvest()
        self.assertEqual(self.recs()["/"]["name"], "Zoo OS")
        self.assertEqual(validate.validate(self.repo, check_views=False), [])

    def test_rename_moves_the_record(self):
        self.run_harvest()
        store.set_curated(self.repo, f"{SID}#skills/pdf", tags=["pdf"])
        res = self.run_harvest(full_name="Acme/Zoo-Next")
        new = "gh:acme/zoo-next"
        self.assertEqual(res["source"], new)
        self.assertEqual(res["renamed_from"], SID)
        self.assertFalse(sources.exists(self.repo, SID))
        rec = sources.get(self.repo, new)
        self.assertEqual(rec["aliases"], [SID])
        self.assertEqual(rec["url"], "https://github.com/Acme/Zoo-Next")
        self.assertEqual(self.recs(new)["skills/pdf"]["tags"], ["pdf"])
        self.assertEqual(sources.add(self.repo, sources.build(self.repo, "https://github.com/acme/zoo", "collection",
                                                              name="x", description="x", kinds=["skill"],
                                                              access="free"))[1]["id"], new)
        self.assertEqual(validate.validate(self.repo, check_views=False), [])


class ListAndStubTest(RegistryCase):
    def test_awesome_list_links_become_leads(self):
        up = self.tmp / "list"
        write(up / "README.md", "# List\n- [a](https://github.com/one/repo)\n- [b](https://github.com/two/other.git)\n"
                                "- https://github.com/topics/x\n")
        commit(up)
        sources.add(self.repo, sources.build(self.repo, "https://github.com/acme/list", "awesome-list", name="L",
                                             description="Links.", kinds=["skill"], access="free"))
        res = harvest.harvest(self.repo, "gh:acme/list", clone_url=str(up), meta=meta(), log=lambda *_: None)
        self.assertEqual(res["status"], "mined")
        self.assertEqual(sorted(sources.get(self.repo, "gh:acme/list")["leads_to"]), ["gh:one/repo", "gh:two/other"])

    def test_pointer_marketplace_writes_plugin_stub_in_origin(self):
        up = self.tmp / "market"
        write(up / ".claude-plugin/marketplace.json", json.dumps({"plugins": [
            {"name": "sup", "description": "Superpowers.", "source": {"source": "url", "url": "https://github.com/Obra/Sup.git"}},
            {"name": "sub", "source": {"source": "git-subdir", "url": "https://github.com/x/mono.git", "path": "plugins/sub"}}]}))
        commit(up)
        sources.add(self.repo, sources.build(self.repo, "https://github.com/acme/market", "marketplace", name="M",
                                             description="Pointers.", kinds=["plugin"], access="free"))
        harvest.harvest(self.repo, "gh:acme/market", clone_url=str(up), meta=meta(), log=lambda *_: None)
        stub = store.load_source(self.repo, "gh:obra/sup")[0]
        self.assertEqual((stub["id"], stub["added_by"], stub["seen_in"]), ("gh:obra/sup#/", "lead", ["gh:acme/market"]))
        self.assertEqual(store.load_source(self.repo, "gh:x/mono")[0]["id"], "gh:x/mono#plugins/sub")
        self.assertEqual(validate.validate(self.repo, check_views=False), [])


class ImportRobustnessTest(RegistryCase):
    def test_source_import_goes_on_and_normalises_web_paths(self):
        path = self.tmp / "s.yaml"
        path.write_text(dump_yaml([
            {"id": "web:developers.openai.com/codex/plugins", "url": "https://developers.openai.com/codex/plugins",
             "name": "Codex plugins", "type": "vendor", "description": "d", "kinds": ["plugin"], "access": "free"},
            {"id": "nonsense", "url": "https://x.example.com", "name": "x", "type": "vendor", "description": "d",
             "kinds": ["plugin"], "access": "free"},
            {"url": "https://github.com/a/b", "name": "B", "type": "collection", "description": "d",
             "kinds": ["skill"], "access": "free"},
        ]), encoding="utf-8")
        res = sources.import_file(self.repo, path)
        self.assertEqual([o for _, o, _ in res], ["added", "rejected", "added"])
        self.assertTrue(sources.exists(self.repo, "web:developers.openai.com/codex-plugins"))

    def test_search_log_import_skips_lines_already_there_and_bad_lines(self):
        line = {"on": "2026-12-06", "engine": "web", "query": "q", "purpose": "p", "by": "t", "reviewed": 1}
        path = self.tmp / "l.jsonl"
        write(path, json.dumps(line) + "\n{broken\n" + json.dumps(line) + "\n")
        self.assertEqual(searchlog.import_file(self.repo, path)[0::2], (1, 1))
        added, problems, present = searchlog.import_file(self.repo, path)
        self.assertEqual((added, len(problems), present), (0, 1, 2))


class ScaleViewsFindTest(RegistryCase):
    def test_capped_pages_source_pages_and_part_of_in_find(self):
        cfg = load_yaml(self.root / "config.yaml")
        cfg["views"] = {"page_max": 2}
        (self.root / "config.yaml").write_text(dump_yaml(cfg), encoding="utf-8")
        server = FakeOllama()
        try:
            self.use_ollama(server)
            sources.add(self.repo, sources.build(self.repo, "https://github.com/a/many", "collection", name="Many",
                                                 description="d", kinds=["skill"], access="free"))
            rows = [{"id": "gh:a/many#/", "name": "Sales department", "kind": "team", "source": "gh:a/many",
                     "url": "u", "description": "A sales team.", "harvested": "2026-12-06", "added_by": "import"}]
            rows += [{"id": f"gh:a/many#skills/s{i}", "name": f"s{i}", "kind": "skill", "source": "gh:a/many",
                      "url": "u", "description": f"Cold email skill number {i}.", "harvested": "2026-12-06",
                      "part_of": "gh:a/many#/", "popularity": {"stars": i, "as_of": "2026-12-06"}}
                     for i in range(5)]
            write_jsonl(self.root / "ingredients/gh/a/many.jsonl", rows)
            views.write(self.repo)
            page = (self.root / "catalog/kinds/skill.md").read_text(encoding="utf-8")
            self.assertEqual(page.count("| [s"), 2)
            self.assertIn("| [s4]", page)
            self.assertEqual((self.root / "catalog/sources/gh/a/many.md").read_text(encoding="utf-8").count("| [s"), 5)
            self.assertEqual(validate.validate(self.repo), [])
            search.build(self.repo, log=lambda *_: None)
            results, _ = search.find(self.repo, "cold email skill")
            hit = next(r for r in results if r["kind"] == "skill")
            self.assertEqual((hit["part_of_name"], hit["part_of_kind"], hit["access"]), ("Sales department", "team", "free"))
        finally:
            server.close()


class GlobTest(RegistryCase):
    def test_globs(self):
        g = layouts.glob_re
        self.assertTrue(g("docs/**").match("docs/a/b.md"))
        self.assertTrue(g("**/SKILL.md").match("SKILL.md"))
        self.assertTrue(g("*/*.md").match("Engineering/x.md"))
        self.assertFalse(g("*/*.md").match("a/b/x.md"))
        self.assertTrue(layouts.is_translation("docs/zh-CN/skills/x/SKILL.md"))
        self.assertFalse(layouts.is_translation("docs/go/skills/x/SKILL.md"))
