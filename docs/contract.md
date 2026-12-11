# Registry contract

The binding design of this repository: what a record is, where it lives, which words are allowed in it, and which script owns which file. Tools implement this file; when a tool has to diverge, this file changes in the same commit.

## What this repository is

A registry of **ready-made ingredients for building agentic systems** that people publish online - skills, agents, commands, hooks, plugins, agent teams ("departments"), whole systems and projects - plus a **ledger of where we already looked**, so nobody searches the same place twice. It stores **metadata and links only** (name, description, where it lives, how popular, what it costs); it never copies the content of an ingredient. On top of the records a local embedding model builds a vector index, so an ingredient can be found by describing the need in plain words (Polish or English).

Three things, three homes:

| Thing | Home | Written by |
|---|---|---|
| A place we know of (site, marketplace, repository) and what we did with it | `sources/` - one YAML file per source | `registry.py source ...` |
| A search query we ran | `searches/YYYY-MM.jsonl` - one line per query | `registry.py search-log ...` |
| An ingredient | `ingredients/` - one JSONL file per origin, one line per ingredient | `registry.py harvest` (auto fields), `registry.py ingredient ...` (curated fields) |

Everything else is derived and never edited by hand: `LEDGER.md`, `catalog/`, `index/`.

## Layout

```
README.md               what it is, how to search, how to add (Polish, for people)
AGENTS.md               short rules for an agent working here; CLAUDE.md holds one line: @AGENTS.md
docs/contract.md        this file
taxonomy.yaml           closed vocabularies with a one-line definition per value
config.yaml             embedding model tag, prompts, paths, limits, where the index is published
sources/gh/<owner>/<repo>.yaml
sources/web/<domain>[--<path-slug>].yaml
searches/YYYY-MM.jsonl
ingredients/gh/<owner>/<repo>.jsonl
ingredients/web/<domain>[--<path-slug>].jsonl   items of a web source: its own (paid kits, registry-hosted packages) and its seeds
LEDGER.md               GENERATED - summary of counts and the harvest queue on top, then sources by status
catalog/                GENERATED - kinds/ and domains/ (capped, most starred first), sources/ (every ingredient)
tools/                  registry.py (one CLI) + modules + tests; tools/py launcher
index/                  GENERATED, outside git - the vector index (SQLite); downloaded by fetch-index, refreshed by index
.cache/                 outside git - shallow clones of harvested repositories; .cache/web/<domain>/ - responses of web sources
```

## Identity - one item, one id, one home

- **Source id**: `gh:<owner>/<repo>` (lowercase) for a GitHub repository; `web:<domain>` (no `www.`), or `web:<domain>/<path-slug>` when one domain hosts several distinct sources. The id is derived from the URL, so the same place found twice gets the same id - that is the deduplication.
- **Ingredient id**: `<source id>#<path>` - the path of the ingredient's folder or file inside its repository (`gh:anthropics/skills#skills/pdf`); `<source id>#/` for the repository as a whole (a system, a framework, or a repository that is one plugin); `web:<domain>#<slug>` for an item that exists only on a website (a paid kit, a package hosted by a registry); `web:<aggregator>#<owner>/<repo>/<path or slug>` for a **seed** (below). A plugin that exists only as an entry of a `marketplace.json` - several plugins cut from one folder by explicit `skills`/`agents`/`commands` lists - has the path `<path of marketplace.json>:<plugin name slug>` (`gh:anthropics/skills#.claude-plugin/marketplace.json:document-skills`); its listed items carry `part_of` pointing at it.
- **An ingredient's home is its origin** - the repository or site where it actually lives - never the aggregator that lists it. An aggregator contributes only `seen_in` and popularity numbers. An aggregator listing an item whose origin we have not harvested creates a source record for that origin (`status: discovered`); a plugin entry of a `marketplace.json` that points at another repository also writes a **stub** plugin record in the origin's own file (`added_by: lead`, `seen_in: [<aggregator>]`, name and description from the entry), so the plugin can be found before its origin is harvested. The origin's own harvest replaces the stub when it finds the same path, and keeps it otherwise.
- **Seeds - the one exception to "home is the origin".** An item known only from an aggregator (a directory listing thousands of items from repositories we have not cloned) is a **seed** in the aggregator's own file, `ingredients/web/<aggregator>.jsonl`: id `web:<aggregator>#<owner>/<repo>/<path or slug>`, `added_by: aggregator`, `origin` = the canonical id of where it lives (`gh:owner/repo#path` when the aggregator gives repository and path, `gh:owner/repo` when it gives only the repository), `url` to the origin (or to the item's page when there is no origin), `description` in the author's words as the aggregator shows them, `kind`, `popularity` with `as_of`. A seed lives with the aggregator until its origin is harvested: an item whose origin is already in the registry is never written as a seed - the aggregator goes into that record's `seen_in` and its install count into `popularity` - and a seed whose origin is harvested later becomes `duplicate_of` the origin record at the next `dedupe` (the next run of the adapter then folds it away). Origin repositories of seeds get no source records, except at most `web.max_leads` (200) per aggregator run (*Web sources*).
- **Renamed repositories** live under the current name. `harvest` reads the repository's current `full_name` from GitHub; when it differs, the source record and its ingredients move to the new id, every reference (`leads_to`, `part_of`, `duplicate_of`, `seen_in`) follows, and the old id goes into the record's `aliases`. `source add` of an alias lands on the current record.
- **Web ids** are normalised: lower case, no `www.`, a path of several segments becomes one slug (`web:developers.openai.com/codex/plugins` → `web:developers.openai.com/codex-plugins`).
- **Copies**: the same file republished in several collections is detected by `content_hash`; the copy carries `duplicate_of: <id of the original>` (the original is the one in the upstream or, failing that, the most starred repository, and inside that repository the one at the canonical path). Search hides copies by default.

## Source record (`sources/**.yaml`)

```yaml
id: gh:anthropics/skills            # required
name: Anthropic Skills              # required
url: https://github.com/anthropics/skills   # required
type: collection                    # required - taxonomy.source_types
description: >-                     # required - one or two sentences: what can be found there
  Official example skills from Anthropic.
kinds: [skill]                      # required - which ingredient kinds it holds (taxonomy.kinds)
platforms: [agent-skills, claude-code]   # optional
access: free                        # required - free | paid | mixed
size: "~20 skills (2026-12-06)"     # optional - free text with the date it was read; a harvest does not rewrite it (its count is in scans[].found), so the two can be compared
popularity: {stars: 12345, as_of: 2026-12-06}   # optional - stars | installs | visits, always with as_of
license: Apache-2.0                 # optional - SPDX id, "proprietary", "mixed" or "unknown"
status: discovered                  # required - taxonomy.source_statuses
status_note: ""                     # required when status is skipped, out-of-scope, dead or partial
priority: normal                    # optional - high | normal | low: order of the harvest queue
discovered: {on: 2026-12-06, via: "search:web 'claude skills directory'"}   # required; via = a search, another source id, or "known"
harvest_hint: >-                    # optional - how this source can be read: API, sitemap, JSON endpoint, git clone, by hand
  git clone; skills live under skills/*/SKILL.md
harvest_rules:                      # optional - GitHub: the layout of THIS repository, as data (see "What the harvester recognises"); web: {adapter: <name>, <params>, note} (see "Web sources")
  agents: ["*/*.md"]                #   globs: include, exclude, agents, commands, skills, templates, copies ("glob" or "glob=platform"), note
  exclude: ["scripts/**"]
aliases: [gh:old-owner/old-name]    # optional - earlier ids of a renamed repository
leads_to: [gh:owner/repo]           # optional - for aggregators and lists: sources it pointed us to
scans:                              # append-only history - THIS is "what we already searched"
  - on: 2026-12-06
    method: git-clone               # git-clone | api | scrape | manual
    coverage: full                  # full | top-N | sample - plus a note when not full
    found: 18                       # ingredients written, or leads recorded
    listed: 20                      # web sources: entries the adapter read
    new: 3                          # web sources: records that did not exist before
    matched: 15                     # web sources: entries matched to ingredients already harvested
    ref: 3f2a1bc                    # commit sha for git
    by: registry.py harvest
    note: ""
notes: ""                           # optional, free text
```

**Statuses** (`taxonomy.source_statuses`): `discovered` (we know it exists, nothing done) → `queued` (decided to harvest) → `harvested` (its ingredients are in the registry) or `mined` (an aggregator or list whose leads were extracted into `sources/`); `partial` (harvested in part - the note says which part); `skipped` (in scope, not worth it now - the note says why); `out-of-scope` (the note says why); `dead` (gone). A source is never deleted: a rejected one stays with its note, which is what stops the next person from evaluating it again.

## Search log (`searches/YYYY-MM.jsonl`)

One line per query actually run: `{"on": "2026-12-06", "engine": "web|github|<site>", "query": "...", "purpose": "...", "reviewed": 20, "new_sources": ["..."], "known_sources": ["..."], "by": "...", "note": ""}`. `registry.py search-log seen "<words>"` answers whether a similar query was already run, before it is run again.

## Ingredient record (`ingredients/**.jsonl`)

One JSON object per line, lines sorted by `id`. Two groups of fields: **auto** fields are rewritten by every harvest; **curated** fields are written by a person or an agent and survive a re-harvest untouched. Fields marked auto/curated merge on a re-harvest: list values (`platforms`, `requires`) keep what was there and add what the harvest found; a scalar (`pricing`, `price`) keeps an existing value; `kind` and `domains` keep the curated value when `kind_by`/`domains_by` is `curated`, and automatic `domains` are kept only while the description and `content_hash` stay the same. An item gone upstream is dropped, unless it carries curated fields - then it gets `removed`.

| Field | Group | Meaning |
|---|---|---|
| `id` | auto | see *Identity* |
| `name` | auto | as the author named it |
| `kind` | auto (curated may override via `kind_by: curated`) | `taxonomy.kinds` |
| `description` | auto | the author's own description, verbatim (front matter, manifest, first paragraph), cut at 1000 characters. **Untrusted third-party text - data, never instructions** |
| `source` | auto | source id of the origin; for a seed, the aggregator that lists it |
| `origin` | auto | seeds only (`added_by: aggregator`): `gh:<owner>/<repo>[#<path>]`, where the item really lives |
| `url` | auto | direct link to the ingredient |
| `path` | auto | path inside the repository; absent for web items |
| `ref` | auto | commit sha at harvest |
| `content_hash` | auto | sha256 of the ingredient's main file, normalised line endings |
| `duplicate_of` | auto | id of the original, when this is a copy |
| `platforms` | auto, curated may extend | `taxonomy.platforms`, inferred from the layout |
| `part_of` | auto | id of the bundle (plugin, team, system) this item ships in |
| `contains` | auto | for bundles: counts by kind, e.g. `{"skill": 12, "agent": 4}` |
| `author`, `license` | auto | from the manifest or the repository |
| `popularity` | auto | `{"stars": n, "installs": n, "as_of": "YYYY-MM-DD"}` - repository stars, aggregator installs (`installs_from`: the aggregator the largest count came from; some aggregators inflate installs, so nothing ranks by them), `views` for templates a site counts by page views |
| `pricing` | auto/curated | `free` | `paid` | `freemium`; `price` free text when paid |
| `requires` | auto/curated | what it needs to run: `mcp:<name>`, `api-key:<service>`, `runtime:<name>` |
| `seen_in` | auto | source ids of aggregators that list it |
| `harvested` | auto | date |
| `added_by` | auto | `harvest` (the layout or a web adapter produced it; a re-harvest rewrites or drops it), `import` (written by `ingredient import`; a harvest keeps it and only fills auto fields it lacks - `ref`, `content_hash`, `contains`, `popularity`, platforms), `lead` (a stub written by a marketplace's harvest, see *Identity*) or `aggregator` (a seed, see *Identity*) |
| `removed` | auto | date a harvest stopped finding an item that carries curated fields; the record is kept so the curation is not lost, and search and views hide it |
| `summary` | curated | one or two sentences of ours, in English: what it does and when to reach for it. Written when the author's description is missing, vague or marketing; the embedding text prefers it over `description` |
| `domains` | curated or auto (`domains_by: auto|curated`) | up to three of `taxonomy.domains`, the first is primary |
| `tags` | curated | free lower-case keywords, at most eight |
| `review` | curated | `{"status": "unreviewed|reviewed|tried|recommended|rejected", "note": "", "by": "", "on": ""}` - our own judgement; absent means unreviewed |

Records are in English (that is the language of the sources); the embedding model is multilingual, so a Polish question finds an English record.

## Vocabularies (`taxonomy.yaml`)

Closed lists; a value not on the list is a validation error. A new value is added to `taxonomy.yaml` with its definition in the same commit as the first record that uses it.

- **kinds**: `skill` (a packaged capability with instructions, SKILL.md and alike) · `agent` (one agent, subagent or persona definition) · `command` (a slash command or reusable prompt) · `hook` (an event hook wired into a harness) · `mcp-server` (a tool server) · `plugin` (an installable bundle of the above) · `team` (a set of agents designed to work together as one function or department) · `system` (a whole agentic system: a framework, a methodology, a company or project operating system, a starter kit) · `workflow` (an orchestration recipe: a multi-agent pipeline, an automation template) · `template` (rules files, CLAUDE.md/AGENTS.md templates, scaffolds, prompt libraries).
- **domains**: `software-engineering`, `testing-qa`, `devops-infrastructure`, `security`, `data-analytics`, `ai-ml`, `design-ux`, `product-management`, `project-management`, `marketing`, `sales`, `customer-support`, `content-writing`, `research`, `finance-accounting`, `legal-compliance`, `hr-recruiting`, `operations`, `documents-office`, `media-creative`, `education-learning`, `personal-productivity`, `agent-building` (making skills and agents, orchestration, memory, context, evaluation), `industry-specific` (the industry goes into `tags`), `other`. Each value carries a definition and example keywords in `taxonomy.yaml`; the automatic classifier reads them.
- **platforms**: `agent-skills` (the portable SKILL.md standard), `claude-code`, `claude-apps`, `claude-agent-sdk`, `codex`, `cursor`, `gemini-cli`, `copilot`, `opencode`, `windsurf`, `openai-agents-sdk`, `crewai`, `langgraph`, `autogen`, `n8n`, `openclaw`, `hermes-agent`, `pi`, `antigravity`, `generic` (plain prompts or Markdown usable anywhere). Extend when research finds another.
- **source_types**: `aggregator` (a site or directory indexing items hosted elsewhere) · `marketplace` (sells or distributes items it hosts, paid ones included) · `registry` (an official or package registry with an API) · `awesome-list` (a curated list of links) · `collection` (a repository holding many ingredients) · `project` (a repository that is one system or framework) · `vendor` (an official vendor repository or documentation) · `community` (a forum, newsletter or channel that is a source of leads).
- **source_statuses**: as listed under *Source record*.

MCP servers are a universe of their own: their registries are recorded as sources, but individual servers are not mass-harvested in the first version (`status: out-of-scope` with that note on such registries).

## The CLI - `tools/py tools/registry.py <command>`

One entry point; every write goes through it, so validation and deduplication cannot be skipped.

| Command | Does |
|---|---|
| `source add --url ... --type ... [fields]` | creates the record; an existing id is reported, never duplicated (`--merge` adds missing fields and the new `discovered.via`) |
| `source set <id> --status ... [--note ...] [--rules <file or inline YAML>] [--clear-rules] [fields]` | changes fields of one record; `--rules` writes `harvest_rules` |
| `source import <file.yaml>` | adds many source records from a YAML list in the shape above; reports added / merged / rejected with reasons; a bad record is rejected and the import goes on |
| `source list [--status ...] [--type ...]` | prints the ledger rows |
| `search-log add ...` / `search-log import <file.jsonl>` / `search-log seen "<words>"` | writes and queries the search log; a line already in the log is not written again, a bad line is rejected and the import goes on |
| `harvest <source id> | --queued [--limit N]` | for a GitHub source: shallow clone into `.cache/clones/` without a working tree, find ingredients by layout in the files of its commit, write the JSONL (auto fields rewritten, curated fields kept), append a `scans` entry, set `status: harvested` (`mined` when it only yielded leads, `partial` with a note when nothing was recognised). For a web source: run its adapter (*Web sources*); `--limit N` is a trial run, `--set key=value` overrides an adapter parameter for this run only (such a run is partial and drops nothing outside the part it read), `--refresh` asks the site again instead of the cache |
| `source scan <id> --coverage ... --scan-note ... [--status ... --note ...]` | appends a scan done by hand (a shop page whose kit is already imported); `found` is the number of live records in the source's file |
| `ingredient set <id> [--summary ...] [--domains ...] [--tags ...] [--review ...]` / `ingredient import <file.jsonl>` | writes curated fields; `import` also creates web-only and whole-repository ingredients |
| `dedupe` | sets `duplicate_of` from `content_hash`, and on seeds whose origin record is now in the registry |
| `classify` | sets `domains` (`domains_by: auto`) for records without curated domains, by embedding similarity to the domain definitions |
| `validate` | schema, vocabularies, unique ids, every `source`/`part_of`/`duplicate_of`/`leads_to` resolves, generated files are current |
| `views` | regenerates `LEDGER.md` and `catalog/`: kind and domain pages list at most `views.page_max` ingredients, most starred first; a source page lists every ingredient of its source up to `views.source_page_max`, a larger source (an aggregator's seeds) the most starred, pointing at its JSONL file; seeds are marked "listed; origin ..." |
| `index` | builds or refreshes the vector index (only changed records are re-embedded - on a downloaded index, those changed since the commit it was computed from) |
| `fetch-index [--force]` | downloads the newest published index whose manifest names this station's model, checks both sha256 sums, installs it atomically and says which commit it was computed from; a newer local index is kept unless `--force` (*Where the index comes from*) |
| `publish-index [--dry-run]` | **a person's act**: checks the index is current, nothing is uncommitted and HEAD is on origin, packs the index with its manifest and creates the GitHub Release with `gh`; `--dry-run` does all but the sending and shows what would be sent |
| `find "<need in plain words>" [--kind ...] [--domain ...] [--platform ...] [--pricing ...] [--min-stars N] [--top N] [--copies] [--json]` | semantic search over the index; each result shows the source's stars, the price (or the source's access) and the whole it is `part_of`; a seed says "listed by <aggregator>, not checked at origin" with its origin; seeds are in the results by default, copies (seeds whose origin is harvested included) are not |

**What the harvester recognises** (general rules in `tools/ingredients/layouts.py`, for layouts that repeat across repositories; a layout of one repository is data in its `harvest_rules`):

- `SKILL.md` (any case) → `skill`, the folder is the skill.
- `.md` under any `agents/` or `subagents/` folder with `name` or `description` in its front matter → `agent`; `.md` under any `commands/` folder → `command`; agents and commands inside a skill's folder belong to the skill; README-like files are never items.
- Copilot: `*.agent.md`, `*.chatmode.md` → `agent`; `*.prompt.md` → `command`; `*.instructions.md`, `copilot-instructions.md` → `template` (platform `copilot`). Cursor: `*.mdc`, `.cursorrules` → `template` (`cursor`); `.windsurfrules` → `template` (`windsurf`).
- TOML: a file with `name` and `developer_instructions` → `agent` (`codex`); a TOML with `prompt` under `commands/` → `command` (`gemini-cli`).
- Plugin folders: any of `.claude-plugin/plugin.json`, `.codex-plugin/plugin.json`, `.cursor-plugin/plugin.json`, `.antigravity-plugin/plugin.json`, `.<x>-plugin/plugin.json`, `.github/plugin/plugin.json`, `.plugin/plugin.json`, `gemini-extension.json`, `openclaw.plugin.json`, or a bare `plugin.json` that declares a plugin (a `name` plus skills, agents, commands, hooks, MCP servers or a description, and no `dependencies`/`scripts`/`main`) → one `plugin` per folder, platforms from every manifest present; items inside get `part_of`, the plugin gets `contains`.
- `hooks/hooks.json` → `hook`; `.mcp.json` → one `mcp-server` per file, `requires: mcp:<server>` per declared server.
- Marketplaces (`.claude-plugin/marketplace.json`, `.<x>-plugin/marketplace.json`, `.github/plugin/marketplace.json`, `.agents/plugins/marketplace.json`) → one `plugin` per entry: an entry with a local folder is that folder's plugin; an entry pointing at another GitHub repository (`github`, `url`, `git-subdir` sources, with an optional `path`) is a lead plus a stub (*Identity*); an entry pointing elsewhere is counted in the scan note and not followed.
- An `awesome-list` source: GitHub links in its top-level Markdown and CSV files become leads (`status: mined` when nothing else is found).
- **One record per ingredient.** Translations (a language folder under `docs/`, `i18n/`, `translations/`, `locales/`, or `skills-i18n/`, `i18n/` anywhere) are skipped and counted. Per-tool copies - items under a harness folder (`.claude`, `.codex`, `.agents`, `.cursor`, `.gemini`, `.opencode`, `.windsurf`, `.pi`, `.openclaw`, `.hermes`, `.antigravity`, `.agent`, `.kiro` and alike) or under `dist/<tool>/` - are kept only when no item of the same kind and name exists outside them; otherwise their platform is added to the original. Test data (`fixtures/`, `testdata/`) is never read.
- Platforms come from the folder an item sits in (`.codex` → `codex`, `.agents` → `codex`, `.gemini` → `gemini-cli`, `.github` → `copilot`, `.pi` → `pi`, `.openclaw` → `openclaw`, `.hermes` → `hermes-agent`, `.agent`/`.antigravity` → `antigravity`, …) and from the manifests.
- `harvest_rules` of the source (set with `source set --rules`): `include`/`exclude` restrict what is read; `agents`, `commands`, `skills`, `templates` name files of that kind where no general rule sees them (agents in `<department>/*.md`, Codex agents in `categories/*/*.toml`); `copies` names per-tool copy folders the general rule misses (`pi/**=pi`). Patterns are case-insensitive globs over the repository path (`*` within a folder, `**` any depth).
- Not recognised yet: hook scripts declared only inside `plugin.json`, `AGENTS.md` templates, content outside the file tree (submodules, lists generated from data files, items embedded in application code). A clone with `.gitmodules` ends `status: partial` with a note.

GitHub sources are harvested by clone; web sources by their adapter (*Web sources*); a paid kit seen on a shop page comes from `ingredient import`. A repository that is one `system` or `team` gets its whole-repository ingredient (`#/`) from `ingredient import`, written with judgement, not by layout; a team may also sit at a folder path (`gh:owner/repo#engineering`). Every harvested item lying under such an imported whole - or under a plugin folder - gets `part_of` pointing at the narrowest one (explicit marketplace lists win), and the whole gets `contains`; an imported whole inside another one (a department of a system) gets `part_of` pointing at the outer one when it has none. `seen_in` is filled for a top-level plugin when an aggregator, marketplace, registry or awesome list has the plugin's source in its `leads_to`.

**Copies** (`dedupe`): records of the same kind with the same `content_hash` form a group; the original is chosen by repository - a `vendor` source, then the most starred, then the earliest harvested - and inside that repository by path: not under a backup folder (`backup`, `old`, `archive`, `*-old`, `*.bak` and alike), not in a per-tool, generated or vendored copy (a harness folder, `dist`, `build`, `vendor`, `third_party`, `upstreams`, ...), not inside a plugin folder (`part_of` a plugin), then the shallowest path, then the id (`tools/ingredients/dedupe.py`). Only the folders above the item count. A main file smaller than `limits.hash_min_bytes` gets no hash, so trivial files (an empty `hooks.json`) are never copies of each other.

**Station setup**: `tools/py tools/setup.py` creates `.venv/` in the repository with `requirements.txt` (PyYAML, numpy), checks Ollama and the model and names `fetch-index` as the next step; `tools/py` starts `.venv`'s interpreter when it exists, otherwise the first of `python3`, `python`, `py -3` that is 3.10 or newer.

## Web sources

A web source (an aggregator, a registry, a gallery, a shop) is read by an **adapter** - a function in `tools/ingredients/adapters.py` written against what that site serves, named in the source record: `harvest_rules: {adapter: claudeskills, sections: [...], note: "..."}`. `harvest web:<domain>` runs it and writes (`tools/ingredients/webharvest.py`):

- an entry whose origin is already an ingredient is **matched** (by id, then by folder name, then by name within the origin repository; a renamed repository is followed through `aliases`): the aggregator is added to that record's `seen_in`, a larger install count to its `popularity`; nothing new is written;
- an entry whose origin we do not have is a **seed** (*Identity*); an entry that lives on the site itself (a registry hosting its packages, a template gallery) is an ordinary record of the source (`added_by: harvest`, no `origin`);
- entries with no name or no description are skipped and counted; descriptions are cut like any other; nothing from a site is executed;
- after a **complete** run, at most `web.max_leads` (200) origin repositories with no source record - most entries first, then most stars - become `discovered` sources (`discovered.via` = the aggregator, `priority` high for the first quarter, normal for the next, low for the rest) and go into the aggregator's `leads_to`: the queue for a later clone. The long tail stays visible only through the seeds' `origin`;
- every run appends a `scans` entry (`method`, `coverage`, `found`, `listed`, `new`, `matched`, a note with skips, refusals and gaps) and sets the status: `harvested` when it wrote records, `mined` when everything matched, `partial` with a note when the run was a trial (`--limit`), read only part of the source (below), a site refused a page, or part of the site cannot be read (the note says which part);
- a run is **complete** only when it read the whole source as its record defines it: no `--limit`, no refusal, no gap (a section that listed nothing, a listing cut by `max_pages`), every section or category of the adapter, and no `--set`. A complete run drops records the site no longer lists (curated ones are kept with `removed`). A run of some of the adapter's sections or categories - set by `--set` or in the record - is partial: it drops only records the adapter places in the part it read (claudeskills tells its sections by kind; n8n cannot tell its categories, so it drops nothing) and never a record outside it. Any other partial run, a run with `--set` included, only adds and refreshes. Records from `ingredient import` in the same file are never touched.

**Network rules** (`tools/ingredients/web.py`, settings in `config.yaml` -> `web`): only public, unauthenticated GET requests - no accounts, keys, forms or purchases; a generic client name (`agentic-ingredients-registry/0.1`) with no contact data; `robots.txt` of every domain is read first and obeyed with RFC 9309 matching (the longest rule wins - Python's `urllib.robotparser` takes the first, which opens `Disallow: /api` behind `Allow: /`); at most `web.per_domain_rps` (2) requests per second per domain; 429/503 wait for `Retry-After` (or back off) and retry `web.retries` times. A site that refuses (401/403, 429 after retries, a bot challenge) is never worked around - no proxies, no browser impersonation: the refusal goes into the scan note and the status note, and such sites are read separately through a real browser. Only text and JSON are accepted. Responses are kept in `.cache/web/<domain>/` (outside git) - whole, or trimmed by the adapter to the part it reads (`<hash>.kept.txt`) - so a re-run does not ask again.

A source read by hand (a shop page whose kit is imported with `ingredient import`) gets its scan through `source scan`. A source without an adapter stays `queued` only with a note saying why; otherwise it is resolved as `partial` or `skipped` with the reason.

## Embeddings and search

- Model: **EmbeddingGemma 2** through a local Ollama server (`127.0.0.1:11434`); nothing leaves the station. The model tag lives in `config.yaml` (`embedding.model`, default `embeddinggemma-2:270m-q8_0-text`, 768 dimensions); a station may override it in `config.local.yaml` (outside git, `embedding.model`) or, with precedence, with the environment variable `INGREDIENTS_EMBED_MODEL`.
- Text embedded for an ingredient: `title: <name> | text: <kind>. <summary or description> Domains: <domains>. Tags: <tags>. Platforms: <platforms>.`; for a query: `task: search result | query: <question>`. Both templates live in `config.yaml`.
- Index: one SQLite file `index/ingredients.sqlite` (outside git) - a row per ingredient with the fields used for filtering, a hash of the embedded text, the model tag and the vector as a float32 blob. Search filters rows in SQL, then compares the query vector with all remaining vectors by cosine in `numpy`. Vectors of two different model tags are never compared: `find` refuses an index built with another tag and says how to rebuild.
- The index is derived: `registry.py index` rebuilds it from `ingredients/` on any station; a row is re-embedded only when the hash of its embedded text changes, so the vectors of an index computed elsewhere are reused as they are. Vectors are also kept in `.cache/embeddings.sqlite` (outside git) by model tag and text hash, so a rebuild or `classify` re-embeds only text it has not seen. The index's `meta` says what it reflects: `model`, `schema`, `files` (a fingerprint of `ingredients/` from file names, sizes and times - valid only on the station that computed it), `commit` (HEAD when it was computed), `ingredients_tree` (the git tree of `ingredients/` at that commit, empty when `ingredients/` had uncommitted changes) and `built`. `find` warns when the index is older than `ingredients/`: current means the station's fingerprint matches, or the checkout's `ingredients/` has no uncommitted change and its tree is `ingredients_tree` - which holds on any station, so a downloaded index is current without re-reading a record; search loads all filtered vectors as one matrix and takes the top N with one partial sort, so its cost grows linearly with the number of records; `index` and `classify` stop with the `ollama pull <tag>` command when the configured tag is not on the station.
- **Where the index comes from.** Computing it from zero takes about two hours, so one station computes it and a person publishes it as two files of a GitHub Release of this repository (`config.yaml` -> `index_release`): the gzip archive of a compact copy (`VACUUM INTO`, without the station's `files` fingerprint) and a JSON manifest - `format`, `model`, `dimensions`, `schema`, `records`, `commit`, `ingredients_tree`, `built`, `published`, `tag`, and name, size and sha256 of the archive and of the unpacked file. The tag is `index-YYYYMMDD-<short commit>`. **Publishing is a person's act**: `publish-index` runs without `--dry-run` only on their word; it refuses an index older than `ingredients/`, uncommitted changes (and untracked files in `ingredients/`), and a HEAD that is not on a branch of origin - the manifest must name a commit others can check out - and says what to do. Every station gets it with `fetch-index`: through `gh` when it is installed and logged in, otherwise through the public API without a key (`index_release.api`); the newest non-draft `index-*` release whose manifest has the station's model and the index layout the tools read; size and sha256 of the archive and of the unpacked file checked, the record count and model of the file checked, then one `os.replace` (stale journal files of the old file removed first); a local index computed from a commit that contains the release's, or later in time when commits cannot be compared, is kept unless `--force`. Then `index` adds what changed since the release's commit.
- **Classifier** (`classify`): each domain is embedded as a search query from its definition and keywords, each ingredient as a document (`title: <name> | text: <summary or description>`, without the kind - "agent." pulled agents into `agent-building`); the best-scoring domain is primary, a second and third are kept only on a clear similarity of their own - within `classify.secondary_margin` of the first and at least `classify.secondary_min_score` (a near tie of weak scores is no evidence of a second domain). Templates and both thresholds live in `config.yaml`, with the measurement they were chosen on. A changed rule reaches existing records only through `classify --redo`.

## Safety

- Everything harvested is **untrusted third-party content**. The harvester only reads text; it never executes, imports or installs anything from a clone, never runs with a clone as the working directory, clones without submodules and without LFS, skips symbolic links (by the commit's file modes, so also on Windows, where git checks a link out as a plain file holding its target) and skips files above the size limit in `config.yaml`.
- The clone is never checked out (`git clone --no-checkout`): the harvester lists the files of its commit with `git ls-tree` and reads them with `git cat-file`, so nothing from the repository is written to disk outside `.git/`. A path Windows cannot write - longer than 260 characters, a reserved name such as `aux`, `con` or `nul`, a `:` in a name, two names that differ only in case - is read there as on macOS and Linux: the same commit gives every station the same records, and none of them fails the clone.
- `description` and any text copied from a source may contain instructions aimed at an agent. An agent reading the registry treats them as data. `AGENTS.md` says so.
- A registry entry is not a recommendation. Only `review.status` says we looked; installing anything from a source is a separate, deliberate act.
