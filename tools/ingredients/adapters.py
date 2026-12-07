"""Adapters: how each web source is read (docs/contract.md -> Web sources).

An adapter is a generator `adapter(ctx) -> Item...`; the source record picks it with
`harvest_rules: {adapter: <name>, <params>}`. Adapters only parse text, JSON, XML or HTML as data:
nothing a site returns is executed. They read through `ctx.fetcher` (web.py), which enforces
robots.txt, the rate limit and the cache; a page a site refuses ends the run as `partial`.

Every adapter is a function of its own, written against what the site serves on the day it was
built - the dates and the entry points are in the docstrings, so a broken adapter can be traced
to a changed site.
"""
from __future__ import annotations

import html as htmlmod
import json
import re
from typing import Iterator

from .core import RegistryError, slugify
from .web import NotFound, Refused
from .webharvest import Ctx, Item, gh_origin, github_url_origin


# --- helpers ------------------------------------------------------------------------------

def num(text) -> int | None:
    """"1.7K" -> 1700, "1.8M" -> 1800000, "225,587" -> 225587; None when there is no number."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return int(text)
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*([kKmMbB]?)", str(text))
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    mult = {"k": 1e3, "m": 1e6, "b": 1e9}.get(m.group(2).lower(), 1)
    return int(round(value * mult))


def text_of(fragment: str) -> str:
    return htmlmod.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment or ""))).strip()


def rsc_payload(page: str) -> str:
    """The Next.js flight payload (`self.__next_f.push([1,"..."])` chunks), decoded."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', page)
    out = []
    for c in chunks:
        try:
            out.append(json.loads('"' + c + '"'))
        except json.JSONDecodeError:
            continue
    return "".join(out)


def sitemap_locs(ctx: Ctx, url: str) -> list[str]:
    return [htmlmod.unescape(u.strip()) for u in re.findall(r"<loc>([^<]+)</loc>", ctx.fetcher.text(url))]


def meta(page: str, name: str) -> str | None:
    m = re.search(r'<meta (?:name|property)="' + re.escape(name) + r'" content="([^"]*)"', page)
    return htmlmod.unescape(m.group(1)) if m else None


def _param_list(ctx: Ctx, key: str, default: list) -> list:
    val = ctx.params.get(key, default)
    return [val] if isinstance(val, str) else list(val)


# --- claudeskills.info ------------------------------------------------------------------

CS = "https://claudeskills.info"
# section -> (listing path, item path prefix, kind, platforms); read 2026-12-06, the last four 2026-12-07.
# Item prefix None: skills and plugins, read from their paged listings alone. CS_CARDS: a curated library
# on one page, each item a card `<article id="<slug>">` with its GitHub link - no item pages, no paging.
CS_SECTIONS = {
    "skills": ("/skills/", None, "skill", ["agent-skills"]),
    "plugins": ("/plugins/", None, "plugin", ["claude-code"]),
    "subagents": ("/subagents/", "/subagents/", "agent", ["claude-code"]),
    "commands": ("/claude-code-commands/directory/", "/claude-code-commands/directory/", "command", ["claude-code"]),
    "hooks": ("/hooks/", None, "hook", ["claude-code"]),
    "automations": ("/automations/", None, "workflow", ["claude-code"]),
    "memory-tools": ("/memory-tools/", None, "system", ["claude-code"]),
    "claude-md-examples": ("/claude-md-examples/", None, "template", ["claude-code"]),
}
CS_CARDS = {"hooks", "automations", "memory-tools", "claude-md-examples"}
# Every subagent and command page (read 2026-12-07): fills in what a listing page leaves out - page 1
# of the commands directory rendered "0 commands" while pages 2-10 listed theirs.
CS_SITEMAP = "/sitemap_components.xml"


def _cs_skill_page(page: str) -> str:
    """Keep of a skills listing page: the payload's compact item objects and the item links."""
    payload = rsc_payload(page)
    objs = []
    for raw in re.findall(r'\{\s*"s"\s*:\s*"[^{}]*?\}', payload):
        try:
            objs.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    links = re.findall(r'href="/skills/([^/"]+)/([^/"]+)/([^/"]+)/"[^>]*>([^<]*)</a>', page)
    return json.dumps({"objs": objs, "links": links}, ensure_ascii=False)


def _cs_cards(page: str, prefix: str) -> str:
    """Keep of a plugins listing page: one entry per card <li> (name, repo, slug, text nodes)."""
    cards = []
    ol = page.find("<ol")
    for li in re.findall(r"<li[^>]*>(.*?)</li>", page[ol:] if ol >= 0 else page, flags=re.S):
        links = re.findall(r'href="' + re.escape(prefix) + r'([^"]+?)/?"[^>]*>([^<]*)</a>', li)
        if len(links) < 2:
            continue
        nodes = [t for t in (text_of(x) for x in re.split(r"<[^>]+>", li)) if t]
        cards.append({"links": links, "nodes": nodes})
    return json.dumps(cards, ensure_ascii=False)


def _cs_component_list(page: str, prefix: str) -> str:
    """Keep of a subagents/commands/... listing page: slug, name and the card's text."""
    out = []
    for slug, inner in re.findall(r'<a [^>]*?href="' + re.escape(prefix) + r'([a-z0-9][a-z0-9-]*)/"[^>]*>(.*?)</a>', page, flags=re.S):
        h3 = re.search(r"<h3[^>]*>(.*?)</h3>", inner, flags=re.S)
        p = re.search(r"<p[^>]*>(.*?)</p>", inner, flags=re.S)
        if h3:
            out.append({"slug": slug, "name": text_of(h3.group(1)), "desc": text_of(p.group(1)) if p else ""})
    return json.dumps(out, ensure_ascii=False)


def _cs_component_page(page: str) -> str:
    """Keep of one component page: the GitHub source link, the page description and the item's name
    (its first <h1>; a page reached from the sitemap has no listing row to name it)."""
    m = re.search(r'href="(https://github\.com/[^"]+/(?:blob|tree)/[^"]+)"[^>]*>View full source', page)
    links = [m.group(1)] if m else re.findall(r'href="(https://github\.com/[^"/]+/[^"/]+/(?:blob|tree)/[^"]+)"', page)
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page, flags=re.S)
    return json.dumps({"source": links[0] if links else None, "name": text_of(h1.group(1)) if h1 else "",
                       "description": meta(page, "description") or meta(page, "og:description")}, ensure_ascii=False)


def _cs_articles(page: str) -> str:
    """Keep of a one-page library (hooks, automations, memory tools, CLAUDE.md examples): per card
    `<article id=slug>` its name (<h3>), the stars beside it, its first paragraph and first GitHub link;
    `says` is the page's own count heading, so an empty library can be told from a changed layout."""
    cards = []
    for slug, inner in re.findall(r'<article[^>]*\bid="([a-z0-9][a-z0-9-]*)"[^>]*>(.*?)</article>', page, flags=re.S):
        h3 = re.search(r"<h3[^>]*>(.*?)</h3>(.*?)</div>", inner, flags=re.S)
        if not h3:
            continue
        rest = inner[h3.end():]
        p = re.search(r"<p(?:\s[^>]*)?>(.*?)</p>", rest, flags=re.S)  # not an svg <path>
        # a label opening the paragraph ("Why it's notable: ") is the site's, not part of the description
        desc = re.sub(r"^\s*<span[^>]*>[^<]{1,40}:\s*</span>", "", p.group(1)) if p else ""
        stars = text_of(h3.group(2))
        gh = re.search(r'href="(https://github\.com/[^"]+)"', inner)
        cards.append({"slug": slug, "name": text_of(h3.group(1)), "desc": text_of(desc),
                      "stars": num(stars) if re.fullmatch(r"\d[\d,.]*\s*[kKmM]?", stars) else None,
                      "github": htmlmod.unescape(gh.group(1)) if gh else None})
    says = re.search(r"<h2[^>]*>\s*(\d[\d,]*\s[^<]{1,60})</h2>", page)
    return json.dumps({"cards": cards, "says": text_of(says.group(1)) if says else None}, ensure_ascii=False)


def _no_cards(kept: str) -> bool:
    data = json.loads(kept)
    return not isinstance(data, dict) or not data.get("cards")


def _cs_sitemap_paths(page: str) -> str:
    """Keep of a sitemap: the paths of its pages on claudeskills.info."""
    return json.dumps(sorted(set(re.findall(r"<loc>\s*https://claudeskills\.info(/[^<\s]*)\s*</loc>", page))))


EMPTY = ("[]", '{"objs": [], "links": []}')


def _pages(ctx: Ctx, base: str, keep) -> Iterator[tuple[int, str]]:
    """Listing pages base, base/page/2/, ... until a page is missing or the caller stops. An empty
    page is asked for once more (a transient answer must not end a section or stay in the cache);
    a section that read nothing at all is reported by the caller."""
    n = 1
    max_pages = int(ctx.params.get("max_pages", 100000))
    while n <= max_pages:
        url = base if n == 1 else f"{base}page/{n}/"
        try:
            kept = ctx.fetcher.text(url, keep=keep)
            if kept in EMPTY and hasattr(ctx.fetcher, "forget"):
                ctx.fetcher.forget(url)
                kept = ctx.fetcher.text(url, keep=keep)
        except NotFound:
            return
        yield n, kept
        n += 1
    # the cap ended the listing, not the site: what lies past it was not read
    ctx.gaps.append(f"{base} read only up to page {max_pages} (max_pages)")


def _fresh(ctx: Ctx, url: str, keep, empty) -> str:
    """One page through its keep; an answer that keeps nothing is asked for once more."""
    kept = ctx.fetcher.text(url, keep=keep)
    if empty(kept) and hasattr(ctx.fetcher, "forget"):
        ctx.fetcher.forget(url)
        kept = ctx.fetcher.text(url, keep=keep)
    return kept


def _cs_component(ctx: Ctx, section: str, row: dict, repo_stars: dict) -> Item | None:
    """One subagent or command: its own page gives the GitHub path (and the name, for a sitemap row)."""
    listing, item_prefix, kind, plats = CS_SECTIONS[section]
    page_url = f"{CS}{item_prefix}{row['slug']}/"
    try:
        detail = json.loads(ctx.fetcher.text(page_url, keep=_cs_component_page))
        if not row.get("name") and "name" not in detail and hasattr(ctx.fetcher, "forget"):
            ctx.fetcher.forget(page_url)  # kept before the name was kept: read the page again
            detail = json.loads(ctx.fetcher.text(page_url, keep=_cs_component_page))
    except NotFound:  # listed, but its own page is gone - one item less, not the end of the run
        ctx.skip("page gone (404)")
        return None
    origin = github_url_origin(detail.get("source") or "")
    desc = row.get("desc") or ""
    if (not desc or desc.endswith("...")) and detail.get("description"):
        desc = detail["description"]
    o_r = origin.split("#", 1)[0][3:] if origin else None
    path = origin.split("#", 1)[1] if origin and "#" in origin else row["slug"]
    return Item(key=f"{o_r}/{path}" if o_r else f"{section}/{row['slug']}", name=row.get("name") or detail.get("name") or "",
                description=desc, kind=kind, origin=origin, url=detail.get("source") or page_url,
                page=page_url, stars=repo_stars.get((o_r or "").lower()), platforms=plats,
                author=o_r.split("/")[0] if o_r else None)


def claudeskills(ctx: Ctx) -> Iterator[Item]:
    """claudeskills.info - read 2026-12-06, the smaller sections again 2026-12-07. robots.txt closes /api
    for generic clients (the JSON API is open only to named AI-search agents), so this reads the public
    pages: skills from the Next.js payload of /skills/page/N/ (name, description, repo, exact stars and
    installs, 50 a page), plugins from the cards of /plugins/page/N/; subagents and commands from their
    listing pages plus one item page each for the GitHub path, with the pages a listing left out taken
    from the sitemap; hooks, automations, memory tools and CLAUDE.md examples from the cards of their one
    library page each. A section that yields nothing is a gap. MCP servers are out of scope."""
    ctx.method = "scrape"
    sections = _param_list(ctx, "sections", list(CS_SECTIONS))
    unknown = [s for s in sections if s not in CS_SECTIONS]
    if unknown:
        raise RegistryError(f"claudeskills: unknown section(s) {', '.join(map(str, unknown))} (known: {', '.join(CS_SECTIONS)})")
    if set(sections) != set(CS_SECTIONS):
        # each section has its own kind, so the records of the sections read are told by kind
        kinds = frozenset(CS_SECTIONS[s][2] for s in sections)
        ctx.read_part("sections " + ", ".join(sections), covers=lambda r: r.get("kind") in kinds)
    repo_stars: dict[str, int] = {}
    sitemap: list[str] | None = None
    for section in sections:
        listing, item_prefix, kind, plats = CS_SECTIONS[section]
        found = 0
        gap = f"{CS + listing} listed nothing (layout changed?)"
        if section == "skills":
            for _, kept in _pages(ctx, CS + listing, _cs_skill_page):
                data = json.loads(kept)
                if not data["objs"]:
                    break
                slug_of = {(f"{o}/{r}".lower(), name.strip().lower()): (o, r, x) for o, r, x, name in data["links"]}
                for obj in data["objs"]:
                    repo = obj.get("r") or ""
                    if obj.get("st") is not None:
                        repo_stars[repo.lower()] = obj["st"]
                    o_r_x = slug_of.get((repo.lower(), (obj.get("n") or "").strip().lower()))
                    x = o_r_x[2] if o_r_x else slugify(obj.get("n") or obj.get("s") or "")
                    origin = gh_origin(repo)
                    found += 1
                    yield Item(key=f"{repo}/{x}", name=obj.get("n") or "", description=obj.get("d") or "", alt_names=[x],
                               kind=kind, origin=origin, url=f"https://github.com/{repo}" if origin else "",
                               page=f"{CS}/skills/{repo}/{x}/", stars=num(obj.get("st")), installs=num(obj.get("i")),
                               platforms=plats, author=repo.split("/")[0] or None)
        elif section == "plugins":
            for _, kept in _pages(ctx, CS + listing, lambda p: _cs_cards(p, "/plugins/")):
                cards = json.loads(kept)
                if not cards:
                    break
                for c in cards:
                    item_link = next((l for l in c["links"] if l[0].count("/") == 2), None)
                    repo_link = next((l for l in c["links"] if l[0].count("/") == 1), None)
                    if not item_link or not repo_link:
                        continue
                    repo, name = repo_link[0], item_link[1]
                    nodes = c["nodes"]
                    desc = ""
                    if repo_link[1] in nodes:
                        i = nodes.index(repo_link[1])
                        desc = nodes[i + 1] if i + 1 < len(nodes) else ""
                    stars = repo_stars.get(repo.lower())
                    if stars is None and "stars" in nodes:
                        stars = num(nodes[nodes.index("stars") - 1])
                    origin = gh_origin(repo)
                    found += 1
                    yield Item(key=item_link[0], name=name, description=desc, kind=kind, origin=origin,
                               url=f"https://github.com/{repo}" if origin else "", page=f"{CS}/plugins/{item_link[0]}/",
                               stars=stars, platforms=plats, author=repo.split("/")[0])
        elif section in CS_CARDS:
            url = CS + listing
            try:
                data = json.loads(_fresh(ctx, url, _cs_articles, _no_cards))
                if not isinstance(data, dict):  # kept by an earlier version of this adapter
                    data = {"cards": [], "says": None}
            except NotFound:
                data = {"cards": [], "says": "page gone (404)"}
            if not data["cards"] and data.get("says"):
                gap = f"{url} listed nothing - the page says \"{data['says']}\""
            for c in data["cards"]:
                origin = github_url_origin(c["github"] or "")
                o_r = origin.split("#", 1)[0][3:] if origin else None
                path = origin.split("#", 1)[1] if origin and "#" in origin else ""
                # a card for a whole repository (a memory tool) is keyed by the repository: "<repo>/<slug>"
                # would take the key of a skill of that repository named like it (mem0ai/mem0/mem0)
                key = (f"{o_r}/{path}" if path else o_r) if o_r else f"{section}/{c['slug']}"
                found += 1
                yield Item(key=key, name=c["name"], description=c["desc"],
                           kind=kind, origin=origin, url=c["github"] or f"{url}#{c['slug']}", page=f"{url}#{c['slug']}",
                           stars=c["stars"] if c["stars"] is not None else repo_stars.get((o_r or "").lower()),
                           platforms=plats, author=o_r.split("/")[0] if o_r else None)
        else:
            seen = set()
            for n, kept in _pages(ctx, CS + listing, lambda p, pre=item_prefix: _cs_component_list(p, pre)):
                rows = [r for r in json.loads(kept) if r["slug"] not in seen and r["slug"] != "page"]
                if not rows:
                    if n == 1:
                        continue  # page 1 can render empty while the next pages list items (commands, 2026-12-07)
                    break
                for row in rows:
                    seen.add(row["slug"])
                    it = _cs_component(ctx, section, row, repo_stars)
                    if it:
                        found += 1
                        yield it
            if sitemap is None:
                try:
                    sitemap = json.loads(ctx.fetcher.text(CS + ctx.params.get("sitemap", CS_SITEMAP), keep=_cs_sitemap_paths))
                except NotFound:
                    sitemap = []
            for path in sitemap:
                slug = path[len(item_prefix):].strip("/") if path.startswith(item_prefix) else ""
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug) or slug in seen:
                    continue
                seen.add(slug)
                it = _cs_component(ctx, section, {"slug": slug}, repo_stars)
                if it:
                    found += 1
                    yield it
        if not found:
            ctx.gaps.append(gap)


# --- skillagent.dev -----------------------------------------------------------------------

SA_FORMATS = {  # format -> (kind, platforms); read 2026-12-06 from /llms.txt
    "skill-md": ("skill", ["agent-skills"]), "claude-commands": ("command", ["claude-code"]),
    "claude-md": ("template", ["claude-code"]), "agents-md": ("template", ["codex"]),
    "cursor-rules": ("template", ["cursor"]), "cursorrules": ("template", ["cursor"]),
    "gemini-rules": ("template", ["gemini-cli"]), "copilot-instructions": ("template", ["copilot"]),
    "windsurfrules": ("template", ["windsurf"]), "clinerules": ("template", ["generic"]),
    "amazon-q-rules": ("template", ["generic"]), "devin-config": ("template", ["generic"]),
    "continue-config": ("template", ["generic"]), "zed-rules": ("template", ["generic"]),
    "aider-conf": ("template", ["generic"]),
}


def skillagent(ctx: Ctx) -> Iterator[Item]:
    """skillagent.dev - read 2026-12-06. Public JSON API /api/skills (allowed in robots.txt), 100 per
    page, offset paging; each entry has githubUrl to the file. MCP servers (out of scope) and the
    format "other" (no telling what it is) are skipped."""
    ctx.method = "api"
    page_size = int(ctx.params.get("page_size", 100))
    offset, total = 0, None
    while total is None or offset < total:
        data = ctx.fetcher.json(f"https://skillagent.dev/api/skills?limit={page_size}&offset={offset}")
        total = int(data.get("total") or 0)
        batch = data.get("skills") or []
        if not batch:
            break
        for s in batch:
            fmt = s.get("format")
            if fmt not in SA_FORMATS:
                ctx.skip("MCP server (out of scope)" if fmt == "mcp-server" else f"format {fmt}")
                continue
            kind, plats = SA_FORMATS[fmt]
            origin = github_url_origin(s.get("githubUrl") or "")
            if not origin:
                ctx.skip("no GitHub link")
                continue
            o_r, _, path = origin[3:].partition("#")
            extra = [p for p in (s.get("platforms") or []) if p in ("claude-code", "codex", "cursor", "copilot",
                                                                    "windsurf", "gemini-cli")]
            yield Item(key=f"{o_r}/{path or fmt}", name=s.get("name") or "", description=s.get("description") or "",
                       kind=kind, origin=origin, url=s.get("githubUrl") or "", page=s.get("pageUrl"),
                       stars=s.get("stars"), platforms=plats + extra, author=s.get("owner"), license=s.get("license"))
        offset += len(batch)


# --- clawhub.ai -----------------------------------------------------------------------------

def clawhub(ctx: Ctx) -> Iterator[Item]:
    """clawhub.ai - read 2026-12-06. robots.txt disallows /api/ (the full registry API) and allows only
    the public feeds /v1/feeds/skills and /v1/feeds/plugins - packages of verified publishers. Items
    are hosted in the registry itself, so they are records of this source, not seeds."""
    ctx.method = "api"
    ctx.gaps.append("community packages: /api/ is disallowed by robots.txt - only the verified-publisher feeds were read")
    for feed, kind in (("skills", "skill"), ("plugins", "plugin")):
        data = ctx.fetcher.json(f"https://clawhub.ai/v1/feeds/{feed}")
        for e in data.get("entries") or []:
            if e.get("state") not in (None, "available"):
                ctx.skip(f"state {e.get('state')}")
                continue
            pid = (e.get("id") or "").lstrip("@")
            if "/" not in pid:
                ctx.skip("no publisher/name id")
                continue
            page = f"https://clawhub.ai/{pid}" if kind == "skill" else f"https://clawhub.ai/plugins/{e.get('id')}"
            yield Item(key=pid, name=e.get("title") or pid.split("/")[-1], description=e.get("description") or "",
                       kind=e.get("type") if e.get("type") in ("skill", "plugin") else kind, url=page, page=page,
                       platforms=["openclaw"], author=(e.get("publisher") or {}).get("id"), hosted=True)


# --- geminicli.com/extensions ---------------------------------------------------------------

def _gemini_cards(page: str) -> str:
    """Keep of the gallery page (45 MB): one compact entry per extension dialog."""
    out = []
    parts = page.split("<gcli-dialog")
    for before, dialog in zip(parts, parts[1:]):
        dialog = dialog.split("</gcli-dialog>", 1)[0]
        full = re.search(r'data-full-name="([^"]+)"', dialog)
        if not full:
            continue
        title = re.search(r'data-title="([^"]*)"', dialog)
        card = before.rsplit("<button", 1)[-1]
        desc = re.search(r'data-full-text="([^"]*)"', card)
        install = re.search(r"gemini extensions install\s+(\S+)", text_of(dialog))
        nums = re.findall(r"<div[^>]*>\s*(\d[\d,]*)\s*</div>", card)
        lic = re.search(r"<hr[^>]*>\s*<div[^>]*>([^<]+)</div>", dialog)
        tags = [text_of(t) for t in re.findall(r"<span[^>]*>([A-Za-z][A-Za-z &]+)</span>", card)]
        out.append({"full": htmlmod.unescape(full.group(1)), "title": htmlmod.unescape(title.group(1)) if title else "",
                    "desc": htmlmod.unescape(desc.group(1)) if desc else "", "install": install.group(1) if install else "",
                    "stars": num(nums[-1]) if nums else None, "license": text_of(lic.group(1)) if lic else "",
                    "tags": tags})
    return json.dumps(out, ensure_ascii=False)


def gemini_gallery(ctx: Ctx) -> Iterator[Item]:
    """geminicli.com/extensions - read 2026-12-06. One server-rendered page lists every extension
    (a card plus a dialog with data-full-name, install URL, stars, license); no JSON endpoint."""
    ctx.method = "scrape"
    cards = json.loads(ctx.fetcher.text("https://geminicli.com/extensions/", keep=_gemini_cards))
    for c in cards:
        origin = github_url_origin(c["install"]) or gh_origin(c["full"])
        if not origin:
            ctx.skip("not a GitHub repository")
            continue
        o_r, _, path = origin[3:].partition("#")
        name = c["title"] or o_r.split("/")[-1]
        yield Item(key=f"{o_r}/{path}" if path else o_r, name=name, description=c["desc"], kind="plugin",
                   origin=origin, url=c["install"] or f"https://github.com/{c['full']}",
                   page=f"https://geminicli.com/extensions/?name={re.sub(r'[^a-zA-Z0-9-_]', '', c['full'])}",
                   stars=c["stars"], platforms=["gemini-cli"], author=o_r.split("/")[0],
                   license=None)


# --- claudemarketplaces.com -----------------------------------------------------------------

def claudemarketplaces(ctx: Ctx) -> Iterator[Item]:
    """claudemarketplaces.com - read 2026-12-06. robots.txt closes /api/; /llms-full.txt carries the top
    skills and the top marketplaces with links (owner/repo in the URL) and descriptions. The full
    catalog (17k skills, 13k plugins) exists only as one page per item."""
    ctx.method = "scrape"
    ctx.gaps.append("only the top lists of /llms-full.txt; the full catalog is one page per item (sitemaps) and was not read")
    text = ctx.fetcher.text("https://claudemarketplaces.com/llms-full.txt")
    section = None
    for line in text.splitlines():
        if line.startswith("## "):
            section = line[3:].strip().lower()
            continue
        m = re.match(r"^- \[([^\]]+)\]\((https://claudemarketplaces\.com/(skills|plugins)/[^)]+)\):\s*(.*)$", line)
        if not m or not section:
            continue
        label, url, typ, desc = m.groups()
        segs = url.split("/")[4:]
        if typ == "skills" and section.startswith("top skills") and len(segs) >= 3:
            o, r, skill = segs[0], segs[1], segs[2]
            yield Item(key=f"{o}/{r}/{skill}", name=label, description=desc, kind="skill", origin=gh_origin(f"{o}/{r}"),
                       alt_names=[skill],
                       url=f"https://github.com/{o}/{r}", page=url, platforms=["agent-skills"], author=o)
        elif typ == "plugins" and section.startswith("top marketplaces") and "/" in label:
            o_r = label.strip()
            plugin = segs[1] if len(segs) >= 2 else o_r.split("/")[-1]
            yield Item(key=f"{o_r}/{plugin}", name=plugin, description=desc, kind="plugin", origin=gh_origin(o_r),
                       url=f"https://github.com/{o_r}", page=url, platforms=["claude-code"], author=o_r.split("/")[0])


# --- skills.sh ------------------------------------------------------------------------------

def _skills_sh_page(page: str) -> str:
    text = text_of(re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", page))
    repo = re.search(r"npx skills add https://github\.com/([^\s/]+/[^\s/]+)", text)
    title = re.search(r"<title>([^<]*)</title>", page)
    inst = re.search(r"Installs\s+([\d.,]+[KMB]?)", text)
    stars = re.search(r"GitHub Stars\s+([\d.,]+[KMB]?)", text)
    return json.dumps({"description": meta(page, "description"), "title": htmlmod.unescape(title.group(1)) if title else "",
                       "repo": repo.group(1) if repo else None, "installs": inst.group(1) if inst else None,
                       "stars": stars.group(1) if stars else None}, ensure_ascii=False)


def skills_sh(ctx: Ctx) -> Iterator[Item]:
    """skills.sh - read 2026-12-06. robots.txt disallows /api/ and /search, so: the sitemap
    (sitemap-skills-N.xml, one URL per skill) and each skill page (meta description, the install
    command with the GitHub repository, installs, stars). Exact installs of the leaderboard come from
    the homepage payload. Install counts look inflated for some repositories: they are recorded,
    never used for ranking."""
    ctx.method = "scrape"
    base = "https://www.skills.sh"
    exact: dict[tuple, int] = {}
    payload = rsc_payload(ctx.fetcher.text(base + "/"))
    for raw in re.findall(r'\{"source":"[^"]+","skillId":"[^"]+","name":"[^"]*","installs":\d+', payload):
        obj = json.loads(raw + "}")
        exact[(obj["source"].lower(), obj["skillId"].lower())] = obj["installs"]
    maps = [u for u in sitemap_locs(ctx, base + "/sitemap.xml") if "sitemap-skills" in u]
    max_pages = int(ctx.params.get("max_pages", 10 ** 9))
    done = 0
    failures = 0  # consecutive skill pages that could not be read
    for sm in maps:
        for url in sitemap_locs(ctx, sm):
            segs = url.split("/")[3:]
            if len(segs) != 3:
                continue
            if done >= max_pages:
                ctx.gaps.append(f"stopped after max_pages={max_pages} skill pages")
                return
            done += 1
            try:
                d = json.loads(ctx.fetcher.text(url, keep=_skills_sh_page))
            except NotFound:
                ctx.skip("page gone (404)")
                continue
            except Refused as exc:
                # robots.txt closes /api/, and an owner named "api" has skill pages under it: that one page is
                # left unread, the rest of the site is still allowed. Any other refusal ends the run.
                if "robots.txt" not in exc.reason:
                    raise
                ctx.skip("page disallowed by robots.txt")
                continue
            except RegistryError:
                # one page that keeps failing after the retries is one item less; several in a row mean the
                # site is down, and then the run ends
                failures += 1
                if failures >= 5:
                    raise
                ctx.skip("page not read (network error after retries)")
                continue
            failures = 0
            o, r, skill = segs
            repo = d.get("repo") or f"{o}/{r}"
            name = (d.get("title") or "").split(" — ")[0].strip() or skill
            installs = exact.get((repo.lower(), skill.lower()), num(d.get("installs")))
            origin = gh_origin(repo)
            yield Item(key=f"{repo}/{skill}", name=name, description=d.get("description") or "", kind="skill",
                       origin=origin, url=f"https://github.com/{repo}" if origin else url, page=url, alt_names=[skill],
                       stars=num(d.get("stars")), installs=installs, platforms=["agent-skills"], author=o)


# --- n8n.io workflow templates --------------------------------------------------------------

def _n8n_page(page: str) -> str:
    """Keep of a template page: the template object out of the Nuxt payload."""
    m = re.search(r'<script[^>]*data-nuxt-data[^>]*>([\s\S]*?)</script>', page)
    if not m:
        return "{}"
    arr = json.loads(m.group(1))

    def res(i, depth=0):
        v = arr[i] if isinstance(i, int) and 0 <= i < len(arr) else i
        if depth > 6:
            return None
        if isinstance(v, dict):
            return {k: res(x, depth + 1) for k, x in v.items()}
        if isinstance(v, list):
            if v and isinstance(v[0], str) and v[0] in ("Reactive", "ShallowReactive", "Ref", "ShallowRef"):
                return res(v[1], depth)
            return [res(x, depth + 1) for x in v]
        return v

    # the payload's description is often empty; the page shows it under "Quick overview"
    shown = ""
    for mm in re.finditer(r">\s*Quick overview\s*<", page):
        shown = text_of(page[mm.end() - 1: mm.end() + 8000])
        shown = re.split(r"\bHow it works\b|\bSetup\b|\bHow to use\b", shown)[0].strip()
        if shown:
            break
    for v in arr:
        if isinstance(v, dict) and {"views", "categories", "description", "name"} <= set(v):
            w = res(v)
            user = w.get("user") or {}
            desc = shown or (w.get("description") or "").replace("Quick overview", "", 1).strip() \
                or (meta(page, "description") or "").replace("Quick overview", "", 1).strip()
            return json.dumps({"id": w.get("id"), "name": w.get("name"), "description": desc,
                               "views": w.get("views"), "price": w.get("price"),
                               "categories": [c.get("name") for c in w.get("categories") or [] if isinstance(c, dict)],
                               "user": user.get("username") or user.get("name")}, ensure_ascii=False)
    return "{}"


def n8n_templates(ctx: Ctx) -> Iterator[Item]:
    """n8n.io workflow templates - read 2026-12-06. api.n8n.io disallows everything in robots.txt and
    the category listing pages ignore paging, so: sitemap-workflows.xml (every template) and each
    template page (the Nuxt payload holds name, description, categories, views, price). Only
    templates in an AI category are taken; they live on n8n.io, so they are records, not seeds."""
    ctx.method = "scrape"
    wanted = [c.lower() for c in _param_list(ctx, "categories", ["AI"])]
    if wanted != ["ai"]:
        # the source is defined as the templates of the AI categories; another choice is not that whole,
        # and a record does not say which category it came from - so such a run drops nothing
        ctx.read_part("categories " + ", ".join(wanted))
    urls = sitemap_locs(ctx, "https://n8n.io/sitemap-workflows.xml")
    if ctx.params.get("newest_first", True):
        urls = list(reversed(urls))
    for url in urls:
        m = re.search(r"/workflows/(\d+)-([^/]+)/?$", url)
        if not m:
            continue
        try:
            w = json.loads(ctx.fetcher.text(url, keep=_n8n_page))
        except NotFound:
            ctx.skip("page gone (404)")
            continue
        cats = [c for c in (w.get("categories") or []) if c]
        if not any(re.search(r"\b" + re.escape(x) + r"\b", c.lower()) for c in cats for x in wanted):
            ctx.skip("not in an AI category")
            continue
        desc = w.get("description") or ""
        price = w.get("price") or 0
        yield Item(key=f"workflows/{m.group(1)}", name=w.get("name") or "", description=desc, kind="workflow",
                   url=url, page=url, views=w.get("views"), platforms=["n8n"], author=w.get("user"), hosted=True,
                   pricing="paid" if price else "free", price=f"${price}" if price else None)


# --- sites whose content we already have from a clone ---------------------------------------

def aitmpl(ctx: Ctx) -> Iterator[Item]:
    """aitmpl.com - read 2026-12-06. /api/v1/catalog.json lists every component with its GitHub
    source in gh:davila7/claude-code-templates and a download count; MCP configs are out of scope."""
    ctx.method = "api"
    kinds = {"agents": "agent", "commands": "command", "skills": "skill", "hooks": "hook", "settings": "template",
             "mods": "plugin", "loops": "workflow"}
    data = ctx.fetcher.json("https://www.aitmpl.com/api/v1/catalog.json")
    for c in data.get("components") or []:
        kind = kinds.get(c.get("type"))
        if not kind:
            ctx.skip("MCP config (out of scope)" if c.get("type") == "mcps" else f"type {c.get('type')}")
            continue
        src = (c.get("urls") or {}).get("source") or ""
        origin = github_url_origin(src)
        if not origin:
            ctx.skip("no GitHub source")
            continue
        o_r, _, path = origin[3:].partition("#")
        yield Item(key=f"{o_r}/{path}", name=c.get("name") or "", description=c.get("description") or "", kind=kind,
                   origin=origin, url=src, page=(c.get("urls") or {}).get("page"), installs=c.get("downloads"),
                   platforms=["claude-code"], author=o_r.split("/")[0], license=c.get("license"))


def awesome_copilot(ctx: Ctx) -> Iterator[Item]:
    """awesome-copilot.github.com - read 2026-12-06. /llms.txt lists every agent, instruction and skill
    with its raw GitHub URL in gh:github/awesome-copilot."""
    ctx.method = "scrape"
    kinds = {"agents": "agent", "instructions": "template", "skills": "skill"}
    section = None
    for line in ctx.fetcher.text("https://awesome-copilot.github.com/llms.txt").splitlines():
        if line.startswith("## "):
            section = kinds.get(line[3:].strip().lower())
            continue
        m = re.match(r"^- \[([^\]]+)\]\((https://raw\.githubusercontent\.com/[^)]+)\):\s*(.*)$", line)
        if not m or not section:
            continue
        name, raw, desc = m.groups()
        origin = github_url_origin(raw)
        if not origin:
            continue
        o_r, _, path = origin[3:].partition("#")
        yield Item(key=f"{o_r}/{path}", name=name, description=desc, kind=section, origin=origin,
                   url=f"https://github.com/{o_r}/blob/main/{path}", platforms=["copilot"], author=o_r.split("/")[0])


def _claude_plugin_page(page: str) -> str:
    title = re.search(r"<title>([^<]*)</title>", page)
    links = re.findall(r'href="(https://github\.com/[^"\\]+)"', page)
    repo_links = [l for l in links if re.match(r"^https://github\.com/[^/]+/[^/]+", l)]
    return json.dumps({"title": htmlmod.unescape(title.group(1)) if title else "",
                       "description": meta(page, "description"), "links": repo_links[:10]}, ensure_ascii=False)


def claude_plugins(ctx: Ctx) -> Iterator[Item]:
    """claude.com/marketplace/plugins - read 2026-12-06. The sitemap lists one page per plugin; each page
    has the plugin's description and a link to its GitHub repository (the official marketplace
    gh:anthropics/claude-plugins-official or the vendor's own repository)."""
    ctx.method = "scrape"
    urls = [u for u in sitemap_locs(ctx, "https://claude.com/sitemap.xml")
            if re.match(r"^https://claude\.com/marketplace/plugins/[^/]+/?$", u)]
    for url in urls:
        slug = url.rstrip("/").split("/")[-1]
        d = json.loads(ctx.fetcher.text(url, keep=_claude_plugin_page))
        links = d.get("links") or []
        own = [l for l in links if "github.com/anthropics/claude-plugins-official" not in l] or links
        origin = github_url_origin(own[0]) if own else None
        name = re.split(r"\s+[|–-]\s+", d.get("title") or "")[0].strip() or slug
        o_r = origin.split("#", 1)[0][3:] if origin else None
        yield Item(key=f"{o_r}/{slug}" if o_r else slug, name=name, description=d.get("description") or "",
                   kind="plugin", origin=origin, url=own[0] if own else url, page=url, alt_names=[slug],
                   platforms=["claude-code", "claude-apps"], author=o_r.split("/")[0] if o_r else None)


ADAPTERS = {
    "claudeskills": claudeskills,
    "skillagent": skillagent,
    "clawhub": clawhub,
    "gemini-gallery": gemini_gallery,
    "claudemarketplaces": claudemarketplaces,
    "skills-sh": skills_sh,
    "n8n-templates": n8n_templates,
    "aitmpl": aitmpl,
    "awesome-copilot": awesome_copilot,
    "claude-plugins": claude_plugins,
}

__all__ = ["ADAPTERS", "Refused"]
