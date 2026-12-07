"""Web sources: robots.txt, the polite fetcher, the adapter run (seeds, matches, leads), dedupe of seeds,
find on seeds, and the parsers of the adapters on canned pages. No network: a local HTTP server and
canned responses in a temporary folder."""
from __future__ import annotations

import contextlib
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tools import registry
from tools.ingredients import adapters, dedupe, search, sources, store, validate, views, webharvest
from tools.ingredients.core import RegistryError, dump_yaml, load_yaml
from tools.ingredients.web import Fetcher, NotFound, Refused, Robots
from tools.tests.helpers import FakeOllama, RegistryCase

AGG = "web:example-hub.com"


class CannedFetcher:
    """Answers from files in a folder: url -> body; a missing url is a 404."""

    def __init__(self, pages: dict[str, str], folder: Path):
        self.folder = folder
        self.index = {}
        folder.mkdir(parents=True, exist_ok=True)
        for n, (url, body) in enumerate(pages.items()):
            path = folder / f"{n}.txt"
            path.write_text(body, encoding="utf-8")
            self.index[url] = path
        self.requests = 0
        self.cache_hits = 0
        self.asked: list[str] = []

    def text(self, url, keep=None):
        self.asked.append(url)
        if url not in self.index:
            raise NotFound(url)
        self.requests += 1
        body = self.index[url].read_text(encoding="utf-8")
        return keep(body) if keep else body

    def json(self, url):
        return json.loads(self.text(url))


class RobotsTest(RegistryCase):
    def test_longest_match_wins_and_our_group_is_star(self):
        text = ("User-agent: *\nAllow: /\nDisallow: /api\nAllow: /api/public\n\n"
                "User-agent: Claude-User\nAllow: /api/v1\n")
        r = Robots(text, "agentic-ingredients-registry/0.1")
        self.assertTrue(r.allows("/skills/"))
        self.assertFalse(r.allows("/api/v1/search?q=x"))   # urllib.robotparser would say yes (first match)
        self.assertTrue(r.allows("/api/public/list"))

    def test_named_group_and_wildcards(self):
        r = Robots("User-agent: agentic-ingredients-registry\nDisallow: /*?sort=\nDisallow: /x$\n\nUser-agent: *\nDisallow: /",
                   "agentic-ingredients-registry/0.1")
        self.assertTrue(r.allows("/list"))
        self.assertFalse(r.allows("/list?sort=stars"))
        self.assertFalse(r.allows("/x"))
        self.assertTrue(r.allows("/x/y"))

    def test_empty_robots_allows_everything(self):
        self.assertTrue(Robots("", "a/1").allows("/anything"))


class Server:
    """A local site: routes path -> (status, content type, body, headers)."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.hits: dict[str, int] = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.hits[self.path] = outer.hits.get(self.path, 0) + 1
                route = outer.routes.get(self.path)
                if callable(route):
                    route = route(outer.hits[self.path])
                status, ctype, body, headers = route or (404, "text/plain", "missing", {})
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FetcherTest(RegistryCase):
    def setUp(self):
        super().setUp()
        self.sleeps = []
        self.site = Server({
            "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /private\n", {}),
            "/page": (200, "text/html; charset=utf-8", "<p>hello</p>", {}),
            "/busy": lambda n: (429, "text/plain", "slow down", {"Retry-After": "3"}) if n == 1
            else (200, "application/json", '{"ok": true}', {}),
            "/forbidden": (403, "text/html", "<title>Just a moment...</title>", {}),
            "/image": (200, "image/png", "PNG", {}),
            "/private/x": (200, "text/plain", "secret", {}),
        })
        self.fetcher = Fetcher(self.repo, sleep=self.sleeps.append)

    def tearDown(self):
        self.site.close()
        super().tearDown()

    def test_robots_cache_retry_and_refusals(self):
        b = self.site.base
        self.assertEqual(self.fetcher.text(b + "/page"), "<p>hello</p>")
        self.assertEqual(self.fetcher.text(b + "/page"), "<p>hello</p>")
        self.assertEqual(self.site.hits["/page"], 1)            # the second read came from .cache/web/
        self.assertTrue(self.fetcher.cache_path(b + "/page").exists())
        self.assertEqual(self.fetcher.json(b + "/busy"), {"ok": True})
        self.assertIn(3.0, self.sleeps)                         # Retry-After obeyed
        with self.assertRaises(Refused) as cm:
            self.fetcher.text(b + "/private/x")
        self.assertIn("robots.txt", cm.exception.reason)
        self.assertNotIn("/private/x", self.site.hits)          # never requested
        with self.assertRaises(Refused) as cm:
            self.fetcher.text(b + "/forbidden")
        self.assertIn("403", cm.exception.reason)
        with self.assertRaises(Refused):
            self.fetcher.text(b + "/image")
        with self.assertRaises(NotFound):
            self.fetcher.text(b + "/nothing")

    def test_keep_trims_what_is_cached(self):
        b = self.site.base
        self.assertEqual(self.fetcher.text(b + "/page", keep=lambda p: p.upper()), "<P>HELLO</P>")
        self.assertEqual(self.fetcher.cached(b + "/page", kept=True), "<P>HELLO</P>")
        self.assertIsNone(self.fetcher.cached(b + "/page"))     # only the trimmed copy is kept

    def test_user_agent_is_generic(self):
        self.assertEqual(self.fetcher.user_agent, "agentic-ingredients-registry/0.1")


class WebRunCase(RegistryCase):
    """A registry with one harvested GitHub source and one aggregator using a fake adapter."""

    def setUp(self):
        super().setUp()
        self.items: list = []
        adapters.ADAPTERS["fake"] = self._adapter
        sources.add(self.repo, sources.build(self.repo, "https://github.com/acme/kit", "collection", name="Kit",
                                             description="A kit.", kinds=["skill"], access="free",
                                             status="harvested"))
        store.write_source(self.repo, "gh:acme/kit", [
            {"id": "gh:acme/kit#skills/pdf", "name": "PDF Tools", "kind": "skill", "description": "Fill PDF forms.",
             "source": "gh:acme/kit", "url": "https://github.com/acme/kit/tree/main/skills/pdf", "path": "skills/pdf",
             "popularity": {"stars": 7, "as_of": "2026-12-01"}, "added_by": "harvest", "harvested": "2026-12-01"},
            {"id": "gh:acme/kit#agents/reviewer.md", "name": "reviewer", "kind": "agent", "description": "Reviews.",
             "source": "gh:acme/kit", "url": "https://github.com/acme/kit/blob/main/agents/reviewer.md",
             "path": "agents/reviewer.md", "added_by": "harvest", "harvested": "2026-12-01"},
        ])
        sources.add(self.repo, sources.build(self.repo, "https://example-hub.com", "aggregator", name="Hub",
                                             description="A hub.", kinds=["skill"], access="free", status="queued",
                                             harvest_rules={"adapter": "fake"}))

    def tearDown(self):
        adapters.ADAPTERS.pop("fake", None)
        super().tearDown()

    def _adapter(self, ctx):
        ctx.method = "api"
        yield from self.items

    def run_web(self, **kw):
        return webharvest.harvest_web(self.repo, AGG, fetcher=CannedFetcher({}, self.tmp / "canned"),
                                      log=lambda *_: None, **kw)

    def standard_items(self):
        I = webharvest.Item
        return [
            I(key="acme/kit/skills/pdf", name="pdf", description="PDF forms", kind="skill",
              origin="gh:acme/kit#skills/pdf/SKILL.md".replace("/SKILL.md", ""), installs=900),
            I(key="acme/kit/reviewer", name="Reviewer", description="Reviews code", kind="agent",
              origin="gh:acme/kit"),                                       # matched by name
            I(key="bob/tools/deploy", name="deploy", description="Deploys things", kind="skill",
              origin="gh:bob/tools", stars=50, url="https://github.com/bob/tools"),
            I(key="bob/tools/ship", name="ship", description="Ships things", kind="skill", origin="gh:bob/tools",
              stars=50),
            I(key="carol/one/x", name="x", description="One item", kind="skill", origin="gh:carol/one", stars=999),
            I(key="dave/nodesc/y", name="y", description="  ", kind="skill", origin="gh:dave/nodesc"),
            I(key="hosted/pkg", name="pkg", description="Lives on the hub", kind="skill", hosted=True,
              url="https://example-hub.com/hosted/pkg"),
        ]


class WebRunTest(WebRunCase):
    def test_seeds_matches_leads_and_scan(self):
        self.items = self.standard_items()
        res = self.run_web()
        self.assertEqual((res["matched"], res["seeds"], res["hosted"]), (2, 3, 1))
        self.assertEqual(res["skipped"], {"no description": 1})
        own = {r["id"]: r for r in store.load_source(self.repo, AGG)}
        seed = own[f"{AGG}#bob/tools/deploy"]
        self.assertEqual((seed["added_by"], seed["origin"], seed["source"]), ("aggregator", "gh:bob/tools", AGG))
        self.assertEqual(seed["popularity"]["stars"], 50)
        self.assertNotIn("origin", own[f"{AGG}#hosted/pkg"])
        self.assertEqual(own[f"{AGG}#hosted/pkg"]["added_by"], "harvest")
        kit = {r["id"]: r for r in store.load_source(self.repo, "gh:acme/kit")}
        self.assertEqual(kit["gh:acme/kit#skills/pdf"]["seen_in"], [AGG])
        self.assertEqual(kit["gh:acme/kit#skills/pdf"]["popularity"]["installs"], 900)
        self.assertEqual(kit["gh:acme/kit#skills/pdf"]["popularity"]["installs_from"], AGG)
        self.assertEqual(kit["gh:acme/kit#agents/reviewer.md"]["seen_in"], [AGG])
        rec = sources.get(self.repo, AGG)
        scan = rec["scans"][-1]
        self.assertEqual((scan["method"], scan["coverage"], scan["matched"], scan["new"]), ("api", "full", 2, 4))
        self.assertEqual(rec["status"], "harvested")
        # leads: repositories we did not know, most items first
        self.assertEqual(sources.get(self.repo, "gh:bob/tools")["status"], "discovered")
        self.assertEqual(sources.get(self.repo, "gh:bob/tools")["discovered"]["via"], AGG)
        self.assertIn("gh:bob/tools", rec["leads_to"])
        self.assertEqual(validate.validate(self.repo, check_views=False), [])

    def test_lead_cap_takes_the_biggest(self):
        cfg = load_yaml(self.root / "config.yaml")
        cfg["web"]["max_leads"] = 1
        (self.root / "config.yaml").write_text(dump_yaml(cfg), encoding="utf-8")
        self.repo = type(self.repo).open(self.root)
        self.items = self.standard_items()
        self.run_web()
        self.assertTrue(sources.exists(self.repo, "gh:bob/tools"))       # 2 items beat 1 item with more stars
        self.assertFalse(sources.exists(self.repo, "gh:carol/one"))

    def test_trial_keeps_and_complete_run_drops(self):
        self.items = self.standard_items()
        self.run_web()
        self.items = [i for i in self.standard_items() if i.key != "bob/tools/ship"]
        res = self.run_web(limit=2)
        self.assertEqual(sources.get(self.repo, AGG)["status"], "partial")
        self.assertIn("--limit", sources.get(self.repo, AGG)["status_note"])
        self.assertIn(f"{AGG}#bob/tools/ship", {r["id"] for r in store.load_source(self.repo, AGG)})
        self.assertEqual(res["leads"], 0)                                 # no leads from a trial
        store.set_curated(self.repo, f"{AGG}#carol/one/x", tags=["kept"])
        self.items = [i for i in self.standard_items() if i.key not in ("bob/tools/ship", "carol/one/x")]
        res = self.run_web()
        own = {r["id"]: r for r in store.load_source(self.repo, AGG)}
        self.assertNotIn(f"{AGG}#bob/tools/ship", own)
        self.assertEqual(own[f"{AGG}#carol/one/x"]["removed"], "2026-12-06")   # curated: kept, marked
        self.assertEqual(res["dropped"], 1)

    def test_a_run_with_a_parameter_for_that_run_only_drops_nothing(self):
        self.items = self.standard_items()
        self.run_web()
        self.items = [i for i in self.standard_items() if i.key != "bob/tools/ship"]
        res = self.run_web(overrides={"page_size": 50})
        self.assertEqual((res["complete"], res["dropped"]), (False, 0))
        self.assertIn(f"{AGG}#bob/tools/ship", {r["id"] for r in store.load_source(self.repo, AGG)})
        rec = sources.get(self.repo, AGG)
        self.assertEqual((rec["status"], rec["scans"][-1]["coverage"]), ("partial", "partial"))
        self.assertIn("page_size=50", rec["status_note"])

    def test_imported_kits_are_never_touched(self):
        store.write_source(self.repo, AGG, [{"id": f"{AGG}#kit", "name": "Paid kit", "kind": "team",
                                             "description": "Bought.", "source": AGG, "url": "https://example-hub.com/kit",
                                             "added_by": "import", "harvested": "2026-12-01"}])
        self.items = self.standard_items()
        self.run_web()
        self.assertIn(f"{AGG}#kit", {r["id"] for r in store.load_source(self.repo, AGG)})

    def test_refusal_is_recorded_and_run_is_partial(self):
        def refusing(ctx):
            yield webharvest.Item(key="bob/tools/deploy", name="deploy", description="Deploys", kind="skill",
                                  origin="gh:bob/tools")
            raise Refused("https://example-hub.com/page/2", "HTTP 429")
        adapters.ADAPTERS["fake"] = refusing
        res = self.run_web()
        rec = sources.get(self.repo, AGG)
        self.assertEqual(rec["status"], "partial")
        self.assertIn("429", rec["status_note"])
        self.assertEqual(res["seeds"], 1)

    def test_dedupe_marks_a_seed_once_its_origin_is_harvested(self):
        self.items = self.standard_items()
        self.run_web()
        store.write_source(self.repo, "gh:bob/tools", [
            {"id": "gh:bob/tools#skills/deploy", "name": "deploy", "kind": "skill", "description": "Deploys.",
             "source": "gh:bob/tools", "url": "https://github.com/bob/tools", "path": "skills/deploy",
             "added_by": "harvest", "harvested": "2026-12-06"}])
        res = dedupe.dedupe(self.repo)
        self.assertEqual(res["seeds"], 1)
        own = {r["id"]: r for r in store.load_source(self.repo, AGG)}
        self.assertEqual(own[f"{AGG}#bob/tools/deploy"]["duplicate_of"], "gh:bob/tools#skills/deploy")
        self.assertNotIn("duplicate_of", own[f"{AGG}#bob/tools/ship"])
        # the next adapter run folds it: matched instead of a seed, the origin gets seen_in
        res = self.run_web()
        self.assertEqual(res["matched"], 3)
        bob = store.load_source(self.repo, "gh:bob/tools")[0]
        self.assertEqual(bob["seen_in"], [AGG])
        self.assertNotIn(f"{AGG}#bob/tools/deploy", {r["id"] for r in store.load_source(self.repo, AGG)})

    def test_reharvest_of_origin_keeps_what_aggregators_said(self):
        old = {"id": "gh:a/b#s", "seen_in": ["web:x.com"], "popularity": {"stars": 1, "installs": 5,
                                                                         "installs_from": "web:x.com", "as_of": "2026-12-01"}}
        new = store.merge_curated({"id": "gh:a/b#s", "popularity": {"stars": 2, "as_of": "2026-12-06"}}, old)
        self.assertEqual(new["seen_in"], ["web:x.com"])
        self.assertEqual(new["popularity"], {"stars": 2, "as_of": "2026-12-06", "installs": 5, "installs_from": "web:x.com"})

    def test_checks(self):
        self.assertIn("added_by must be", " ".join(store.check(self.repo, {
            "id": f"{AGG}#a", "name": "a", "kind": "skill", "description": "d", "source": AGG, "url": "u",
            "harvested": "2026-12-06", "added_by": "robot"})))
        self.assertTrue(store.check(self.repo, {
            "id": f"{AGG}#a", "name": "a", "kind": "skill", "description": "d", "source": AGG, "url": "u",
            "harvested": "2026-12-06", "added_by": "aggregator", "origin": "https://github.com/a/b"}))
        rec = sources.get(self.repo, AGG)
        rec["harvest_rules"] = {"adapter": "nope"}
        self.assertTrue(any("unknown" in e for e in sources.check(self.repo, rec)))
        with self.assertRaises(RegistryError):
            webharvest.harvest_web(self.repo, "gh:acme/kit", log=lambda *_: None)

    def test_manual_scan(self):
        store.write_source(self.repo, AGG, [{"id": f"{AGG}#kit", "name": "Paid kit", "kind": "team",
                                             "description": "Bought.", "source": AGG, "url": "https://example-hub.com/kit",
                                             "added_by": "import", "harvested": "2026-12-01"}])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = registry.main(["source", "scan", AGG, "--coverage", "full", "--scan-note", "product page checked",
                                  "--status", "harvested"])
        self.assertEqual(code, 0)
        rec = sources.get(self.repo, AGG)
        self.assertEqual((rec["status"], rec["scans"][-1]["method"], rec["scans"][-1]["found"]), ("harvested", "manual", 1))


CS = "web:claudeskills.info"
CS_PLUGINS = ('<ol><li><a href="/plugins/acme/tools/deployer/">deployer</a><a href="/plugins/acme/tools/">acme/tools</a>'
              '<p>Deploys apps.</p><span>12</span><span>stars</span></li></ol>')


class SectionRunTest(RegistryCase):
    """`harvest web:claudeskills.info --set 'sections=[plugins]'` (the README example) reads one section of eight:
    it may drop a plugin the site no longer lists, never the seeds the other sections wrote."""

    def setUp(self):
        super().setUp()
        sources.add(self.repo, sources.build(self.repo, "https://claudeskills.info", "aggregator", name="Hub",
                                             description="A directory.", kinds=["skill", "plugin", "agent"],
                                             access="free", status="harvested", harvest_rules={"adapter": "claudeskills"}))

        def seed(key, kind):
            o_r = "/".join(key.split("/")[:2])
            return {"id": f"{CS}#{key}", "name": key.split("/")[-1], "kind": kind, "description": f"A {kind}.",
                    "source": CS, "url": f"https://github.com/{o_r}", "added_by": "aggregator", "origin": f"gh:{o_r}",
                    "harvested": "2026-12-01"}
        store.write_source(self.repo, CS, [seed("bob/kit/pdf", "skill"), seed("old/plug/gone", "plugin"),
                                           seed("carol/x/reviewer", "agent")])

    def run_cs(self, **overrides):
        pages = {"https://claudeskills.info/plugins/": CS_PLUGINS}
        return webharvest.harvest_web(self.repo, CS, fetcher=CannedFetcher(pages, self.tmp / "canned"),
                                      log=lambda *_: None, overrides=overrides)

    def ids(self):
        return {r["id"] for r in store.load_source(self.repo, CS)}

    def test_a_run_of_some_sections_drops_only_in_them(self):
        res = self.run_cs(sections=["plugins"], max_pages=1)     # the cap leaves the rest unread: nothing dropped
        self.assertEqual((res["complete"], res["dropped"]), (False, 0))
        self.assertIn(f"{CS}#old/plug/gone", self.ids())
        self.assertIn("max_pages", sources.get(self.repo, CS)["status_note"])

        res = self.run_cs(sections=["plugins"])
        self.assertEqual(self.ids(), {f"{CS}#bob/kit/pdf", f"{CS}#carol/x/reviewer", f"{CS}#acme/tools/deployer"})
        self.assertEqual((res["complete"], res["part"], res["dropped"], res["leads"]),
                         (False, "sections plugins", 1, 0))                  # a plugin gone, no leads from a part
        rec = sources.get(self.repo, CS)
        self.assertEqual((rec["status"], rec["scans"][-1]["coverage"]), ("partial", "partial"))
        self.assertIn("read only sections plugins", rec["status_note"])
        self.assertFalse(sources.exists(self.repo, "gh:acme/tools"))

        # the same narrowing written in the record, not given for one run, is just as partial
        sources.set_fields(self.repo, CS, {"harvest_rules": {"adapter": "claudeskills", "sections": ["plugins"]}})
        res = self.run_cs()
        self.assertEqual((res["complete"], res["overrides"]), (False, {}))
        self.assertIn(f"{CS}#bob/kit/pdf", self.ids())

        with self.assertRaises(RegistryError):
            self.run_cs(sections=["plugin"])                                   # a typo names no section


class WebFindViewsTest(WebRunCase):
    def test_find_marks_seeds_and_filters_stars(self):
        self.items = self.standard_items()
        self.run_web()
        server = FakeOllama()
        try:
            self.use_ollama(server)
            search.build(self.repo, log=lambda *_: None)
            res, _ = search.find(self.repo, "deploys things", top=10)
            seed = next(r for r in res if r["id"] == f"{AGG}#bob/tools/deploy")
            self.assertEqual((seed["added_by"], seed["origin"]), ("aggregator", "gh:bob/tools"))
            res, _ = search.find(self.repo, "things", top=10, min_stars=100)
            self.assertEqual({r["id"] for r in res}, {f"{AGG}#carol/one/x"})
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                registry.main(["find", "deploys things", "--top", "3"])
            self.assertIn(f"listed by {AGG}, not checked at origin (gh:bob/tools", buf.getvalue())
        finally:
            server.close()

    def test_large_source_page_is_capped(self):
        cfg = load_yaml(self.root / "config.yaml")
        cfg["views"]["source_page_max"] = 2
        (self.root / "config.yaml").write_text(dump_yaml(cfg), encoding="utf-8")
        self.repo = type(self.repo).open(self.root)
        self.items = self.standard_items()
        self.run_web()
        page = views.catalog(self.repo)["sources/web/example-hub.com.md"]
        self.assertIn("lists the 2 most starred", page)
        self.assertIn("ingredients/web/example-hub.com.jsonl", page)
        self.assertEqual(page.count("| [x]"), 1)                           # the most starred is listed


class ParserTest(RegistryCase):
    """The adapters on small canned pages shaped like the real ones (read 2026-12-06)."""

    def ctx(self, pages, params=None, limit=None):
        return webharvest.Ctx(fetcher=CannedFetcher(pages, self.tmp / "canned"), params=params or {}, source={},
                              limit=limit, log=lambda *_: None)

    def test_num(self):
        self.assertEqual([adapters.num(x) for x in ("1.7K", "1.8M", "225,587", "12", None, "-")],
                         [1700, 1800000, 225587, 12, None, None])

    def test_claudeskills_skills_and_components(self):
        obj = {"s": "kit-pdf", "n": "pdf", "c": "pdf", "d": "Fill PDF forms.", "r": "Acme/Kit", "st": 1234, "i": 99}
        chunk = json.dumps(json.dumps({"initialItems": [obj]})[1:-1])[1:-1]
        page1 = (f'<a class="x" href="/skills/Acme/Kit/pdf-tools/">pdf</a><script>self.__next_f.push([1,"{chunk}"])</script>')
        comp_list = ('<a class="c" href="/subagents/reviewer/"><div><h3>Reviewer</h3><span>subagent</span></div>'
                     '<p>Reviews code...</p></a>')
        comp_page = ('<meta name="description" content="Reviews code for bugs."/>'
                     '<a href="https://github.com/Acme/Kit/blob/main/agents/reviewer.md" target="_blank">View full source</a>')
        pages = {"https://claudeskills.info/skills/": page1, "https://claudeskills.info/subagents/": comp_list,
                 "https://claudeskills.info/subagents/reviewer/": comp_page}
        items = list(adapters.claudeskills(self.ctx(pages, {"sections": ["skills", "subagents"]})))
        self.assertEqual(len(items), 2)
        skill, agent = items
        self.assertEqual((skill.key, skill.origin, skill.stars, skill.installs), ("Acme/Kit/pdf-tools", "gh:acme/kit", 1234, 99))
        self.assertEqual((agent.kind, agent.origin, agent.description, agent.stars),
                         ("agent", "gh:acme/kit#agents/reviewer.md", "Reviews code for bugs.", 1234))

    def test_claudeskills_smaller_sections_2026_12_07(self):
        """Fragments cut from the pages as served 2026-12-07: page 1 of the commands directory empty while
        page 2 lists (the sitemap gives the rest), one-page libraries of cards, an empty hooks library."""
        d = "/claude-code-commands/directory/"
        cmd_page1 = ('<h1 class="mb-4 text-4xl">Custom Slash Commands Directory</h1><p class="max-w-2xl">0<!-- --> '
                     'commands in the directory. This page shows items 1 – 0 .</p><p>No commands on this page match.</p>')
        cmd_page2 = (f'<a class="group block h-full p-5" href="{d}analyze-sentiment/"><div class="flex"><h3 class="font-bold">'
                     'Analyze Sentiment</h3><span class="flex-shrink-0">command</span></div><p class="text-sm">Analyze market '
                     'sentiment from social media, news, and on-chain metrics</p><div class="flex"><span class="flex"><svg '
                     'class="lucide lucide-star"><polygon points="12 2 15.09 8.26"></polygon></svg><span>2,470</span></span>'
                     '</div></a><a href="/claude-code-commands/directory/page/3/">3</a>')
        item = ('<title>{n} — Claude Code Slash Command | Claude Skills Hub</title><meta name="description" content="{d}"/>'
                '<h1 class="text-3xl md:text-4xl font-bold">{n}</h1><a href="https://github.com/Acme/Kit/blob/main/{p}" '
                'target="_blank" rel="noopener noreferrer" class="x"><svg class="lucide"><path d="M4 22h14"></path></svg>'
                'View full source</a>')
        sitemap = (f"<urlset><url><loc>https://claudeskills.info{d}a11y-scan/</loc></url><url><loc>https://claudeskills.info"
                   f"{d}analyze-sentiment/</loc></url><url><loc>https://claudeskills.info{d}page/2/</loc></url></urlset>")
        memory = ('<h2 class="text-2xl">4 Vault-based Tools</h2><article id="claude-code-memory-setup" class="group"><div class="flex">'
                  '<div><svg class="lucide"><path d="M12 2"></path></svg></div><div><div class="flex"><h3 class="text-lg">'
                  '<a href="#claude-code-memory-setup">Claude Code Memory Setup<svg class="lucide"><path d="M15 3h6"></path>'
                  '</svg></a></h3><span class="inline-flex"><svg class="lucide"><path d="M11.525"></path></svg>818</span></div>'
                  '<div class="mt-1"><span>claude-code</span></div></div></div><p class="mt-4 text-sm">Extracts prior '
                  'conversations into an Obsidian vault plus a lightweight graph.</p><div class="mt-4"><span aria-hidden="true">'
                  '$</span><code>pip install claude-conversation-extractor</code></div><a href="https://github.com/lucasrosati/'
                  'claude-code-memory-setup" target="_blank" rel="noopener noreferrer"><span>lucasrosati/claude-code-memory-setup'
                  '</span></a></article>')
        examples = ('<article id="vercel-skill-authoring-template" class="x"><div><div><svg><path d="M1"></path></svg></div><div>'
                    '<div><h3><a href="#vercel-skill-authoring-template">Vercel Labs Agent Skills — Skill-Authoring Template'
                    '</a></h3><span><svg><path d="M2"></path></svg>29k</span></div><div><span>AGENTS.md</span></div></div></div>'
                    '<div><svg><path d="M3"></path></svg><p class="text-sm"><span class="font-semibold">Why it&#x27;s notable: '
                    '</span>A full SKILL.md skeleton.</p></div><div><p>Read the file</p><a href="https://github.com/vercel-labs/'
                    'agent-skills/blob/main/AGENTS.md" target="_blank"><span>vercel-labs/agent-skills</span></a></div></article>')
        hooks = ('<h2 class="text-2xl font-bold tracking-tight text-foreground md:text-4xl">0 Hook Patterns</h2>'
                 '<p>Deep-link any pattern with its anchor, e.g. <code>/hooks#typecheck-gate</code>.</p>')
        cs = "https://claudeskills.info"
        pages = {cs + d: cmd_page1, cs + d + "page/2/": cmd_page2, cs + "/sitemap_components.xml": sitemap,
                 cs + d + "analyze-sentiment/": item.format(n="Analyze Sentiment", d="Analyze market...", p="commands/analyze-sentiment.md"),
                 cs + d + "a11y-scan/": item.format(n="A11y Scan", d="Scan for accessibility issues.", p="commands/a11y-scan.md"),
                 cs + "/memory-tools/": memory, cs + "/claude-md-examples/": examples, cs + "/hooks/": hooks}
        ctx = self.ctx(pages, {"sections": ["commands", "memory-tools", "claude-md-examples", "hooks"]})
        items = list(adapters.claudeskills(ctx))
        self.assertEqual([(i.kind, i.name, i.origin, i.key) for i in items], [
            ("command", "Analyze Sentiment", "gh:acme/kit#commands/analyze-sentiment.md", "acme/kit/commands/analyze-sentiment.md"),
            ("command", "A11y Scan", "gh:acme/kit#commands/a11y-scan.md", "acme/kit/commands/a11y-scan.md"),   # from the sitemap
            ("system", "Claude Code Memory Setup", "gh:lucasrosati/claude-code-memory-setup",
             "lucasrosati/claude-code-memory-setup"),      # a whole repository: keyed by it, not by "<repo>/<slug>"
            ("template", "Vercel Labs Agent Skills — Skill-Authoring Template", "gh:vercel-labs/agent-skills#AGENTS.md",
             "vercel-labs/agent-skills/AGENTS.md")])
        cmd, page1_cmd, mem, ex = items
        self.assertEqual(cmd.description, "Analyze market sentiment from social media, news, and on-chain metrics")
        self.assertEqual(page1_cmd.description, "Scan for accessibility issues.")
        self.assertEqual((mem.stars, mem.url), (818, "https://github.com/lucasrosati/claude-code-memory-setup"))
        self.assertTrue(mem.description.startswith("Extracts prior conversations"))
        self.assertEqual((ex.stars, ex.description), (29000, "A full SKILL.md skeleton."))
        self.assertEqual(ctx.gaps, ['https://claudeskills.info/hooks/ listed nothing - the page says "0 Hook Patterns"'])

    def test_skillagent(self):
        body = json.dumps({"total": 3, "skills": [
            {"format": "skill-md", "name": "pdf", "description": "PDF.", "githubUrl": "https://github.com/a/b/blob/HEAD/skills/pdf/SKILL.md",
             "stars": 5, "owner": "a"},
            {"format": "mcp-server", "name": "m", "description": "MCP.", "githubUrl": "https://github.com/a/b"},
            {"format": "cursor-rules", "name": "r", "description": "Rules.", "githubUrl": "https://github.com/a/b/blob/main/.cursor/rules/r.mdc"}]})
        ctx = self.ctx({"https://skillagent.dev/api/skills?limit=100&offset=0": body})
        items = list(adapters.skillagent(ctx))
        self.assertEqual([(i.kind, i.origin) for i in items],
                         [("skill", "gh:a/b#skills/pdf"), ("template", "gh:a/b#.cursor/rules/r.mdc")])
        self.assertEqual(ctx.skipped, {"MCP server (out of scope)": 1})

    def test_gemini_gallery(self):
        page = ('<button data-search="x" data-extension-id="ab"><div> ext </div><p data-full-text="Does &amp; things.">'
                '</p><div><div>1,234</div></div></button><gcli-dialog id="dialog-ab" role="dialog" data-title="Ext" '
                'data-full-name="A/B"><code> gemini extensions install https://github.com/A/B </code><hr ><div> MIT </div>'
                '</gcli-dialog>')
        items = list(adapters.gemini_gallery(self.ctx({"https://geminicli.com/extensions/": page})))
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0].name, items[0].origin, items[0].stars, items[0].description),
                         ("Ext", "gh:a/b", 1234, "Does & things."))

    def test_skills_sh(self):
        payload = json.dumps('{"initialSkills":[{"source":"a/b","skillId":"s1","name":"s1","installs":4242,"x":1}]}')[1:-1]
        home = f'<script>self.__next_f.push([1,"{payload}"])</script>'
        page = ('<title>s1 — a/b</title><meta name="description" content="Does s1."/>'
                '<body>$ npx skills add https://github.com/a/b --skill s1 Installs 1.8M GitHub Stars 96.2K</body>')
        pages = {"https://www.skills.sh/": home,
                 "https://www.skills.sh/sitemap.xml": "<loc>https://www.skills.sh/sitemap-skills-1.xml</loc>",
                 "https://www.skills.sh/sitemap-skills-1.xml": "<loc>https://www.skills.sh/a/b/s1</loc><loc>https://www.skills.sh/gone/x/y</loc>",
                 "https://www.skills.sh/a/b/s1": page}
        ctx = self.ctx(pages)
        items = list(adapters.skills_sh(ctx))
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0].name, items[0].origin, items[0].installs, items[0].stars), ("s1", "gh:a/b", 4242, 96200))
        self.assertEqual(ctx.skipped, {"page gone (404)": 1})

    def test_n8n(self):
        nuxt = json.dumps([{"w": 1}, {"id": 2, "name": 3, "views": 4, "description": 5, "price": 6, "categories": 7,
                                     "user": 9}, 77, "Chat bot", 12, "", 0, [8], {"name": 10}, {"username": 11},
                           "AI Chatbot", "ann"])
        page = (f'<p>Quick overview</p><p>Answers chats with an agent.</p><h2>How it works</h2>'
                f'<script type="application/json" data-nuxt-data="nuxt-app" id="__NUXT_DATA__">{nuxt}</script>')
        other = page.replace("AI Chatbot", "Sales")
        pages = {"https://n8n.io/sitemap-workflows.xml": "<loc>https://n8n.io/workflows/77-chat-bot/</loc>"
                                                         "<loc>https://n8n.io/workflows/78-other/</loc>",
                 "https://n8n.io/workflows/77-chat-bot/": page, "https://n8n.io/workflows/78-other/": other}
        ctx = self.ctx(pages, {"newest_first": False})
        items = list(adapters.n8n_templates(ctx))
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0].key, items[0].kind, items[0].hosted, items[0].description, items[0].views),
                         ("workflows/77", "workflow", True, "Answers chats with an agent.", 12))
        self.assertEqual(ctx.skipped, {"not in an AI category": 1})

    def test_awesome_copilot_and_aitmpl(self):
        llms = ("## Agents\n\n- [Expert](https://raw.githubusercontent.com/github/awesome-copilot/main/agents/x.agent.md): Does x.\n"
                "## Skills\n\n- [Pdf](https://raw.githubusercontent.com/github/awesome-copilot/main/skills/pdf/SKILL.md): PDF.\n")
        items = list(adapters.awesome_copilot(self.ctx({"https://awesome-copilot.github.com/llms.txt": llms})))
        self.assertEqual([(i.kind, i.origin) for i in items], [("agent", "gh:github/awesome-copilot#agents/x.agent.md"),
                                                               ("skill", "gh:github/awesome-copilot#skills/pdf")])
        cat = json.dumps({"components": [
            {"type": "agents", "name": "a", "description": "A.", "downloads": 3,
             "urls": {"source": "https://github.com/davila7/claude-code-templates/blob/main/cli-tool/components/agents/x/a.md"}},
            {"type": "mcps", "name": "m", "description": "M.", "urls": {"source": "https://github.com/x/y"}}]})
        ctx = self.ctx({"https://www.aitmpl.com/api/v1/catalog.json": cat})
        items = list(adapters.aitmpl(ctx))
        self.assertEqual([(i.origin, i.installs) for i in items],
                         [("gh:davila7/claude-code-templates#cli-tool/components/agents/x/a.md", 3)])

    def test_origin_helpers(self):
        self.assertEqual(webharvest.github_url_origin("https://github.com/A/B/tree/HEAD/skills/x"), "gh:a/b#skills/x")
        self.assertEqual(webharvest.github_url_origin("https://github.com/A/B"), "gh:a/b")
        self.assertEqual(webharvest.github_url_origin("https://raw.githubusercontent.com/A/B/main/s/SKILL.md"), "gh:a/b#s")
        self.assertIsNone(webharvest.gh_origin("not a repo"))
