"""Identity, YAML I/O, source records, search log, curated fields."""
from __future__ import annotations

import json

from tools.ingredients import searchlog, sources, store
from tools.ingredients.core import RegistryError, dump_yaml, loads_yaml, source_id_from_url
from tools.tests.helpers import RegistryCase, write


class IdentityTest(RegistryCase):
    def test_source_ids_from_urls(self):
        self.assertEqual(source_id_from_url("https://github.com/Anthropics/Skills.git"), "gh:anthropics/skills")
        self.assertEqual(source_id_from_url("github.com/a/b/tree/main/x"), "gh:a/b")
        self.assertEqual(source_id_from_url("https://www.skillsmp.com/top"), "web:skillsmp.com")
        self.assertEqual(source_id_from_url("https://example.com/a", slug="Paid Kits"), "web:example.com/paid-kits")
        with self.assertRaises(RegistryError):
            source_id_from_url("https://github.com/only-owner")

    def test_yaml_keeps_dates_and_on_as_strings(self):
        data = loads_yaml("scans:\n  - on: 2026-12-06\n    found: 3\nok: true\n")
        self.assertEqual(data["scans"][0]["on"], "2026-12-06")
        self.assertIs(data["ok"], True)
        self.assertEqual(loads_yaml(dump_yaml(data)), data)
        self.assertNotIn("'on'", dump_yaml(data))


class SourceTest(RegistryCase):
    def rec(self, **kw):
        base = dict(name="Kit", description="A kit.", kinds=["skill"], access="free", via="search:web 'kits'")
        base.update(kw)
        return sources.build(self.repo, "https://github.com/acme/kit", "collection", **base)

    def test_add_then_exists_then_merge(self):
        self.assertEqual(sources.add(self.repo, self.rec())[0], "added")
        self.assertEqual(sources.add(self.repo, self.rec())[0], "exists")
        outcome, rec, _ = sources.add(self.repo, self.rec(license="MIT", via="gh:other/list"), merge=True)
        self.assertEqual(outcome, "merged")
        saved = sources.get(self.repo, "gh:acme/kit")
        self.assertEqual(saved["license"], "MIT")
        self.assertIn("gh:other/list", saved["discovered"]["via"])
        self.assertTrue((self.root / "sources/gh/acme/kit.yaml").exists())

    def test_rejects_bad_vocabulary_and_missing_note(self):
        outcome, _, errs = sources.add(self.repo, self.rec(kinds=["widget"]))
        self.assertEqual(outcome, "rejected")
        self.assertTrue(any("widget" in e for e in errs))
        sources.add(self.repo, self.rec())
        with self.assertRaises(RegistryError):
            sources.set_fields(self.repo, "gh:acme/kit", {"status": "skipped"})
        sources.set_fields(self.repo, "gh:acme/kit", {"status": "skipped", "status_note": "duplicates gh:x/y"})
        self.assertEqual(sources.list_rows(self.repo, status="skipped")[0]["id"], "gh:acme/kit")

    def test_import_reports_each_outcome(self):
        path = self.tmp / "in.yaml"
        path.write_text(dump_yaml([
            {"url": "https://github.com/a/one", "name": "One", "type": "collection", "description": "d",
             "kinds": ["agent"], "access": "free"},
            {"url": "https://github.com/a/one", "name": "One", "type": "collection", "description": "d",
             "kinds": ["agent"], "access": "free", "license": "MIT"},
            {"url": "https://example.com/list", "name": "L", "type": "nonsense", "description": "d",
             "kinds": ["skill"], "access": "free"},
        ]), encoding="utf-8")
        outcomes = [o for _, o, _ in sources.import_file(self.repo, path)]
        self.assertEqual(outcomes, ["added", "merged", "rejected"])


class SearchLogTest(RegistryCase):
    def test_add_and_seen(self):
        searchlog.add(self.repo, {"engine": "web", "query": "claude code skills directory",
                                  "purpose": "find aggregators", "reviewed": 20, "by": "test",
                                  "new_sources": ["web:skillsmp.com"]})
        self.assertTrue((self.root / "searches/2026-12.jsonl").exists())
        hits = searchlog.seen(self.repo, "directory of Claude Code skills")
        self.assertEqual(len(hits), 1)
        self.assertEqual(searchlog.seen(self.repo, "crewai templates"), [])
        with self.assertRaises(RegistryError):
            searchlog.add(self.repo, {"engine": "web", "query": "x", "purpose": "y", "by": "t",
                                      "new_sources": ["not an id"]})


class CuratedTest(RegistryCase):
    def setUp(self):
        super().setUp()
        sources.add(self.repo, sources.build(self.repo, "https://paidkits.example.com", "marketplace",
                                             name="Paid kits", description="d", kinds=["system"], access="paid"))

    def test_import_creates_web_item_and_set_writes_curated(self):
        path = self.tmp / "items.jsonl"
        write(path, json.dumps({"id": "web:paidkits.example.com#agency-os", "name": "Agency OS", "kind": "system",
                                "description": "A company operating system.", "url": "https://paidkits.example.com/os",
                                "pricing": "paid", "price": "$99"}) + "\n"
              + json.dumps({"id": "web:nowhere.example.com#x", "name": "x", "kind": "skill", "url": "u",
                            "description": "d"}) + "\n")
        results = store.import_file(self.repo, path, lambda sid: sources.exists(self.repo, sid))
        self.assertEqual([o for _, o, _ in results], ["added", "rejected"])
        rec = store.set_curated(self.repo, "web:paidkits.example.com#agency-os", summary="Runs an agency.",
                                domains=["operations"], tags=["Agency"],
                                review={"status": "reviewed", "note": "", "by": "t", "on": "2026-12-06"})
        self.assertEqual(rec["domains_by"], "curated")
        self.assertEqual(rec["tags"], ["agency"])
        with self.assertRaises(RegistryError):
            store.set_curated(self.repo, "web:paidkits.example.com#agency-os", domains=["astrology"])
