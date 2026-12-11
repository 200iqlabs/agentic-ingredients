"""Recognising ingredients in a tree of files by layout (docs/contract.md -> harvester).

The tree is a folder on disk (`Folder`) or, when harvesting, the clone's commit read from git's object
store (`harvest.CommitFiles`) - `scan` asks either one only for its paths, a file's text and whether a
folder exists.

General rules live here, for layouts that repeat across repositories. A layout that only one
repository uses is data: the source record's `harvest_rules` (see `Rules`), set with
`registry.py source set <id> --rules <file.yaml>`.

Everything read here is untrusted text; nothing is executed or imported.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .core import RegistryError, loads_yaml, slugify, source_id_from_url

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    tomllib = None

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache",
             "site-packages", ".next"}
# README-like files are never ingredients.
DOC_NAMES = {"readme.md", "changelog.md", "license.md", "contributing.md", "index.md", "claude.md",
             "agents.md", "security.md", "code_of_conduct.md", "gemini.md", "template.md", "license",
             "notice.md", "support.md", "changes.md", "history.md", "roadmap.md", "faq.md"}
# Test data that looks like ingredients.
FIXTURE_DIRS = {"fixtures", "__fixtures__", "testdata", "test-fixtures", "test_fixtures"}
# Translations: skipped, one record per ingredient (the original).
I18N_DIRS = {"i18n", "skills-i18n", "translations", "locales", "l10n", "localized", "localizations"}
I18N_PARENTS = {"docs", "doc", "i18n", "translations", "locales", "localized", "lang", "languages", "l10n"}
LANGS = {"ar", "bg", "bn", "ca", "cs", "da", "de", "el", "es", "et", "fa", "fi", "fr", "he", "hi", "hr",
         "hu", "id", "it", "ja", "jp", "ko", "kr", "lt", "lv", "ms", "nl", "no", "pl", "pt", "ro", "ru",
         "sk", "sl", "sr", "sv", "th", "tr", "uk", "ur", "vi", "zh", "cn", "tw"}
LANG_RE = re.compile(r"^([a-z]{2})([-_][A-Za-z]{2,4})?$")

# Harness folders: an item inside one is built for that platform. Items in COPY_DIRS are
# per-tool copies: kept only when no item of the same kind and name exists outside them.
DIR_PLATFORMS = {".claude": "claude-code", ".codex": "codex", ".agents": "codex", ".cursor": "cursor",
                 ".gemini": "gemini-cli", ".opencode": "opencode", ".windsurf": "windsurf", ".pi": "pi",
                 ".openclaw": "openclaw", ".hermes": "hermes-agent", ".antigravity": "antigravity",
                 ".agent": "antigravity", ".github": "copilot", ".kiro": None, ".qwen": None, ".trae": None,
                 ".kimi": None, ".codebuddy": None, ".adal": None, ".zed": None, ".roo": None, ".cline": None,
                 ".continue": None, ".amp": None, ".factory": None, ".augment": None, ".junie": None}
COPY_DIRS = set(DIR_PLATFORMS) - {".github"}
TOOL_NAMES = {"claude": "claude-code", "claude-code": "claude-code", "codex": "codex", "cursor": "cursor",
              "gemini": "gemini-cli", "gemini-cli": "gemini-cli", "opencode": "opencode", "windsurf": "windsurf",
              "copilot": "copilot", "github-copilot": "copilot", "pi": "pi", "openclaw": "openclaw",
              "hermes": "hermes-agent", "hermes-agent": "hermes-agent", "antigravity": "antigravity"}

# Plugin manifests, relative to the plugin folder, and the platform each one means.
PLUGIN_MANIFESTS = [(".claude-plugin/plugin.json", "claude-code"), (".codex-plugin/plugin.json", "codex"),
                    (".cursor-plugin/plugin.json", "cursor"), (".antigravity-plugin/plugin.json", "antigravity"),
                    (".github/plugin/plugin.json", "copilot"), (".plugin/plugin.json", None),
                    ("gemini-extension.json", "gemini-cli"), ("openclaw.plugin.json", "openclaw"),
                    ("plugin.json", "copilot")]
GENERIC_PLUGIN_RE = re.compile(r"^(?:(.*)/)?\.[a-z0-9]+-plugin/plugin\.json$")
MARKETPLACE_RE = re.compile(r"^(?:(.*)/)?(\.[a-z0-9]+-plugin|\.github/plugin|\.agents/plugins)/marketplace\.json$")
GITHUB_LINK_RE = re.compile(r"github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
NOT_REPOS = {"orgs", "topics", "sponsors", "features", "settings", "marketplace", "apps", "about", "login",
             "collections", "trending", "issues", "pulls", "search", "explore", "notifications", "site"}


# --- rules of one source ------------------------------------------------------------

def glob_re(pattern: str) -> re.Pattern:
    """`**` any depth, `*` within one folder, `?` one character; case-insensitive, whole path."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(f"^{out}$", re.I)


RULE_KEYS = {"include", "exclude", "agents", "commands", "skills", "templates", "copies", "note"}


@dataclass
class Rules:
    """`harvest_rules` of a source record - the layout of one repository, as data.

    include:   only paths matching these globs are read (default: everything)
    exclude:   paths never read (examples, vendored copies, generated folders)
    agents:    globs of files that are agents (.md or .toml), front matter not required
    commands:  globs of files that are commands
    skills:    globs of files that are skills when not called SKILL.md (the folder is the skill)
    templates: globs of files that are templates (rules files, prompt libraries)
    copies:    globs of per-tool copies, optionally `glob=platform`; kept only when unique
    note:      why the rules are what they are
    """
    include: list = field(default_factory=list)
    exclude: list = field(default_factory=list)
    agents: list = field(default_factory=list)
    commands: list = field(default_factory=list)
    skills: list = field(default_factory=list)
    templates: list = field(default_factory=list)
    copies: list = field(default_factory=list)

    @classmethod
    def from_record(cls, data: dict | None) -> "Rules":
        data = data or {}
        unknown = set(data) - RULE_KEYS
        if unknown:
            raise RegistryError(f"harvest_rules: unknown keys {sorted(unknown)} (allowed: {sorted(RULE_KEYS)})")
        r = cls()
        for key in ("include", "exclude", "agents", "commands", "skills", "templates"):
            setattr(r, key, [glob_re(p) for p in _as_list(data.get(key))])
        for item in _as_list(data.get("copies")):
            pat, _, plat = item.partition("=")
            r.copies.append((glob_re(pat.strip()), plat.strip() or None))
        return r

    @staticmethod
    def match(patterns: list, path: str) -> bool:
        return any(p.match(path) for p in patterns)


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    raise RegistryError(f"harvest_rules: expected a list of strings, got {value!r}")


def check_rules(data, platforms: list[str]) -> list[str]:
    try:
        rules = Rules.from_record(data)
    except RegistryError as exc:
        return [str(exc)]
    except re.error as exc:
        return [f"harvest_rules: bad pattern ({exc})"]
    return [f"harvest_rules: copies platform {p!r} not in taxonomy" for _, p in rules.copies if p and p not in platforms]


# --- reading -------------------------------------------------------------------------

def read_text(path: Path, max_bytes: int) -> str | None:
    """Text of a regular file inside the clone; None for links, big or binary files."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return decode_text(data)


def decode_text(data: bytes) -> str | None:
    """A file's bytes as text with LF line ends; None for binary content."""
    if b"\x00" in data[:4096]:
        return None
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def content_hash(text: str | None, min_bytes: int) -> str | None:
    import hashlib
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


def read_toml(text: str) -> dict:
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    data = {}
    for key in ("name", "description", "developer_instructions", "prompt"):
        m = re.search(rf'^{key}\s*=\s*"((?:[^"\\]|\\.)*)"', text, re.M)
        if m:
            data[key] = m.group(1)
        elif re.search(rf'^{key}\s*=\s*"""', text, re.M):
            data[key] = "..."
    return data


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


def walk(root: Path):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS
                             and not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            yield Path(dirpath) / name


def tree_order(paths) -> list[str]:
    """POSIX relative paths in the order `walk` gives them - a folder's files by name, then its subfolders
    by name - without files under a SKIP_DIRS folder: a commit's listing reads like a folder's."""
    def key(rel: str):
        parts = rel.split("/")
        return [(1, seg) for seg in parts[:-1]] + [(0, parts[-1])]
    return sorted((p for p in paths if not any(seg in SKIP_DIRS for seg in p.split("/")[:-1])), key=key)


class Folder:
    """The files of a folder on disk, as `scan` reads them (a commit: harvest.CommitFiles)."""

    def __init__(self, root: Path):
        self.root = root

    def paths(self):
        for p in walk(self.root):
            yield _rel(self.root, p)

    def read(self, rel: str, max_bytes: int) -> str | None:
        return read_text(self.root / rel, max_bytes)

    def is_dir(self, rel: str) -> bool:
        return (self.root / rel).is_dir()


def under(path: str, folder: str) -> bool:
    return folder == "/" or path == folder or path.startswith(folder.rstrip("/") + "/")


def marketplace_plugin(path: str) -> str | None:
    """The marketplace.json a path `<marketplace.json path>:<plugin slug>` names - a plugin that lives inside
    the marketplace file - or None for a path of the tree, which may hold a `:` of its own (`a:b.md`)."""
    file, sep, slug = path.rpartition(":")
    return file if sep and slug and "/" not in slug and MARKETPLACE_RE.match(file) else None


# --- path classification -------------------------------------------------------------

def is_translation(path: str) -> bool:
    parts = path.split("/")[:-1]
    for i, seg in enumerate(parts):
        low = seg.lower()
        if low in I18N_DIRS:
            return True
        m = LANG_RE.match(seg)
        if m and m.group(1).lower() in LANGS and i > 0 and parts[i - 1].lower() in I18N_PARENTS:
            return True
    return False


def is_fixture(path: str) -> bool:
    return any(seg.lower() in FIXTURE_DIRS for seg in path.split("/")[:-1])


def dir_platforms(path: str) -> list[str]:
    out = []
    for seg in path.split("/")[:-1]:
        plat = DIR_PLATFORMS.get(seg.lower())
        if plat and plat not in out:
            out.append(plat)
    return out


def copy_of(path: str, rules: Rules) -> tuple[bool, str | None]:
    """Is this path a per-tool copy, and for which platform."""
    for pat, plat in rules.copies:
        if pat.match(path):
            return True, plat
    parts = path.split("/")[:-1]
    for i, seg in enumerate(parts):
        low = seg.lower()
        if low in COPY_DIRS:
            return True, DIR_PLATFORMS.get(low)
        if low == "dist" and i + 1 < len(parts):
            return True, TOOL_NAMES.get(parts[i + 1].lower())
    return False, None


# --- recognition ---------------------------------------------------------------------

@dataclass
class Found:
    records: dict = field(default_factory=dict)       # path -> record (without id/source fields)
    leads: dict = field(default_factory=dict)          # source id -> lead info
    members: dict = field(default_factory=dict)        # item path -> plugin path (explicit lists)
    skipped_web_leads: int = 0
    translations: int = 0
    copies_merged: int = 0
    excluded: int = 0
    link_leads: int = 0


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def _add_platform(rec: dict, plat: str | None) -> None:
    if plat and plat not in rec["platforms"]:
        rec["platforms"].append(plat)


def _gh_repo_from(value: str) -> str | None:
    m = GITHUB_LINK_RE.search(value or "")
    if not m:
        return None
    owner, name = m.group(1), m.group(2)
    if name.endswith(".git"):
        name = name[:-4]
    name = name.rstrip(".")
    if owner.lower() in NOT_REPOS or not name:
        return None
    return f"{owner}/{name}"


def scan(root, limits: dict, rules: Rules | None = None, *, mine_links: bool = False) -> Found:
    """Recognise ingredients in a tree: a folder (Path) or anything with `paths()`, `read(rel, max_bytes)`
    and `is_dir(rel)` like `Folder` - the harvester passes the clone's commit. Paths are POSIX, relative
    to the tree's root; links are not files of the tree."""
    files = Folder(root) if isinstance(root, Path) else root
    rules = rules or Rules()
    max_bytes, dlim, hmin = limits["max_file_bytes"], limits["description_chars"], limits["hash_min_bytes"]
    found = Found()
    rels: dict[str, None] = {}   # the files to look at, in tree order
    for rel in files.paths():
        if (rules.include and not rules.match(rules.include, rel)) or rules.match(rules.exclude, rel) \
                or is_fixture(rel):
            found.excluded += 1
            continue
        if is_translation(rel):
            found.translations += 1
            continue
        rels[rel] = None

    def read(rel: str) -> str | None:
        return files.read(rel, max_bytes)

    lower = {rel.lower(): rel for rel in rels}
    cands: dict[str, dict] = {}   # path -> record, before copies are resolved

    def put(path: str, rec: dict, origin: str):
        if path in cands:
            return
        rec.setdefault("platforms", [])
        rec["_origin"] = origin  # the file that made it, for copy detection
        for plat in dir_platforms(origin):
            _add_platform(rec, plat)
        cands[path] = rec

    def manifest(rel: str) -> dict:
        try:
            data = json.loads(read(rel) or "")
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    # 1. plugin folders: any of the manifests, merged into one record per folder
    plugin_dirs: list[str] = []
    for rel in rels:
        folder, plat, bare = None, None, False
        for suffix, platform in PLUGIN_MANIFESTS[:-1]:
            if rel == suffix or rel.endswith("/" + suffix):
                folder, plat = rel[: -len(suffix)].rstrip("/") or "/", platform
                break
        if folder is None:
            m = GENERIC_PLUGIN_RE.match(rel)
            if m:
                folder = m.group(1) or "/"
            elif PurePosixPath(rel).name == "plugin.json":
                folder, plat, bare = str(PurePosixPath(rel).parent), PLUGIN_MANIFESTS[-1][1], True
                folder = "/" if folder == "." else folder
            else:
                continue
        data = manifest(rel)
        if bare and not (data.get("name") and any(k in data for k in ("skills", "agents", "commands", "hooks",
                                                                         "mcpServers", "description"))
                         and not any(k in data for k in ("dependencies", "scripts", "main"))):
            continue  # a bare plugin.json that does not declare a plugin is something else
        rec = cands.get(folder)
        if rec is None or rec.get("kind") != "plugin":
            plugin_dirs.append(folder)
            text = read(rel)
            put(folder, {"kind": "plugin", "name": as_name(data.get("name")) or PurePosixPath(folder).name or "plugin",
                         "description": clean(data.get("description"), dlim),
                         "author": as_name(data.get("author")), "license": as_name(data.get("license")),
                         "content_hash": content_hash(text, hmin), "platforms": [], "_dir": True}, rel)
            rec = cands[folder]
        rec["description"] = rec.get("description") or clean(data.get("description"), dlim)
        _add_platform(rec, plat)

    # 2. skills
    skill_dirs: list[str] = []
    for rel in rels:
        name = PurePosixPath(rel).name
        explicit = rules.match(rules.skills, rel)
        if name.lower() != "skill.md" and not explicit:
            continue
        text = read(rel)
        if text is None:
            continue
        fm, body = split_front_matter(text)
        folder = str(PurePosixPath(rel).parent)
        path = folder if folder != "." else rel
        skill_dirs.append(path)
        put(path, {"kind": "skill", "name": as_name(fm.get("name")) or PurePosixPath(folder).name or "skill",
                   "description": clean(fm.get("description") or first_paragraph(body), dlim),
                   "license": as_name(fm.get("license")), "content_hash": content_hash(text, hmin),
                   "platforms": ["agent-skills"], "_dir": folder != "."}, rel)

    def in_skill(rel):
        return any(under(rel, s) and rel != s for s in skill_dirs)

    # 3. Markdown agents, commands and templates
    for rel in rels:
        pp = PurePosixPath(rel)
        low = pp.name.lower()
        if not low.endswith((".md", ".mdc")) and low not in (".cursorrules", ".windsurfrules") \
                and not low.endswith((".cursorrules", ".windsurfrules")):
            continue
        if low in DOC_NAMES or low == "skill.md" or rel in cands or in_skill(rel):
            continue
        parents = [s.lower() for s in pp.parts[:-1]]
        kind, plat, need_fm = None, None, False
        if rules.match(rules.agents, rel):
            kind = "agent"
        elif rules.match(rules.commands, rel):
            kind = "command"
        elif rules.match(rules.templates, rel):
            kind = "template"
        elif low.endswith((".agent.md", ".chatmode.md")):
            kind, plat = "agent", "copilot"
        elif low.endswith(".prompt.md"):
            kind, plat = "command", "copilot"
        elif low.endswith(".instructions.md") or low == "copilot-instructions.md":
            kind, plat = "template", "copilot"
        elif low.endswith(".mdc") or low.endswith(".cursorrules"):
            kind, plat = "template", "cursor"
        elif low.endswith(".windsurfrules"):
            kind, plat = "template", "windsurf"
        elif "agents" in parents or "subagents" in parents:
            kind, plat, need_fm = "agent", "claude-code", True
        elif "commands" in parents:
            kind, plat = "command", "claude-code"
        if not kind:
            continue
        text = read(rel)
        if text is None:
            continue
        fm, body = split_front_matter(text)
        if need_fm and not (fm.get("name") or fm.get("description")):
            continue
        desc = clean(fm.get("description") or first_paragraph(body), dlim)
        if not desc and not body.strip():
            continue
        if low.startswith("."):          # .cursorrules, .windsurfrules: named after the folder
            stem = pp.parent.name or "rules"
        else:                             # foo.agent.md -> foo
            stem = pp.name.split(".")[0] or pp.stem
        put(rel, {"kind": kind, "name": as_name(fm.get("name")) or stem or pp.stem,
                  "description": desc or f"{kind.capitalize()} {stem}.", "content_hash": content_hash(text, hmin),
                  "platforms": [plat] if plat else [], "_dir": False}, rel)

    # 4. TOML: Codex agents (developer_instructions) and Gemini-style commands
    for rel in rels:
        pp = PurePosixPath(rel)
        if pp.suffix.lower() != ".toml" or in_skill(rel):
            continue
        parents = [s.lower() for s in pp.parts[:-1]]
        explicit_agent, explicit_cmd = rules.match(rules.agents, rel), rules.match(rules.commands, rel)
        if pp.name.lower() in ("pyproject.toml", "cargo.toml", "netlify.toml", "lychee.toml", "config.toml",
                               "rustfmt.toml", "ruff.toml", "taplo.toml") and not (explicit_agent or explicit_cmd):
            continue
        text = read(rel)
        if text is None:
            continue
        data = read_toml(text)
        # a Codex agent carries developer_instructions; a command (Gemini CLI style) a prompt
        if explicit_agent or (data.get("developer_instructions") and data.get("name")):
            kind, plat = "agent", "codex"
        elif explicit_cmd or ("commands" in parents and data.get("prompt")):
            kind, plat = "command", "gemini-cli"
        else:
            continue
        put(rel, {"kind": kind, "name": as_name(data.get("name")) or pp.stem,
                  "description": clean(data.get("description"), dlim) or f"{kind.capitalize()} {pp.stem}.",
                  "content_hash": content_hash(text, hmin), "platforms": [plat], "_dir": False}, rel)

    # 5. hooks and MCP configuration
    for rel in rels:
        pp = PurePosixPath(rel)
        if rel.lower().endswith("hooks/hooks.json"):
            text = read(rel)
            try:
                data = json.loads(text or "")
            except json.JSONDecodeError:
                continue
            hooks = data.get("hooks") if isinstance(data, dict) else None
            events = sorted(hooks.keys()) if isinstance(hooks, dict) else []
            owner = pp.parent.parent.name or "repository"
            put(rel, {"kind": "hook", "name": f"{owner} hooks",
                      "description": clean(data.get("description") if isinstance(data, dict) else "", dlim)
                      or (f"Hooks on: {', '.join(events)}." if events else "Hook configuration."),
                      "content_hash": content_hash(text, hmin), "platforms": ["claude-code"], "_dir": False}, rel)
        elif pp.name == ".mcp.json":
            text = read(rel)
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
                      "content_hash": content_hash(text, hmin), "platforms": ["claude-code"], "_dir": False}, rel)

    # 6. marketplaces
    for rel in sorted(rels):
        m = MARKETPLACE_RE.match(rel)
        if not m:
            continue
        holder = m.group(2)
        base = (m.group(1) or "") if holder.startswith(".") and holder.endswith("-plugin") else ""
        _marketplace(found, cands, files, rel, base, manifest(rel), plugin_dirs, dlim, put)

    # 7. per-tool copies: one record per ingredient
    primary = {}
    for path, rec in cands.items():
        if not copy_of(rec["_origin"], rules)[0]:
            primary.setdefault((rec["kind"], rec["name"].lower()), path)
    for path in list(cands):
        rec = cands[path]
        is_copy, plat = copy_of(rec["_origin"], rules)
        if not is_copy:
            continue
        _add_platform(rec, plat)
        key = (rec["kind"], rec["name"].lower())
        if key in primary:
            for p2 in rec["platforms"]:
                _add_platform(cands[primary[key]], p2)
            del cands[path]
            found.copies_merged += 1
        else:
            primary[key] = path
    found.records = cands
    plugin_dirs = [d for d in dict.fromkeys(plugin_dirs) if d in cands]

    # 8. bundles: part_of and contains
    folder_plugins = sorted((d for d in plugin_dirs if not marketplace_plugin(d)), key=len, reverse=True)
    for path, rec in cands.items():
        owner = found.members.get(path) or next((d for d in folder_plugins if under(path, d) and path != d), None)
        if owner and owner != path:
            rec["_part_of"] = owner
            if rec["kind"] == "skill" and not rec["platforms"][1:]:
                for p2 in cands[owner]["platforms"] if owner in cands else []:
                    _add_platform(rec, p2)
    for rec in cands.values():
        if not rec["platforms"]:
            rec["platforms"] = ["generic"] if rec["kind"] == "template" else ["claude-code"]

    # 9. a list of links (awesome list): GitHub repositories it points at become leads
    if mine_links:
        for rel in rels:
            if PurePosixPath(rel).suffix.lower() not in (".md", ".csv") or rel.count("/") > 1:
                continue
            for m in GITHUB_LINK_RE.finditer(read(rel) or ""):
                gh = _gh_repo_from(m.group(0))
                if not gh:
                    continue
                try:
                    lid = source_id_from_url(f"https://github.com/{gh}")
                except RegistryError:
                    continue
                if lid not in found.leads:
                    found.leads[lid] = {"url": f"https://github.com/{gh}", "names": [], "description": "",
                                        "from_list": True}
                    found.link_leads += 1
    return found


def _marketplace(found, cands, files, rel, base, market, plugin_dirs, dlim, put):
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
        local = local_of(srcv)
        if local is not None:
            if local.startswith(".."):
                continue
            listed = [x for key in ("skills", "agents", "commands") for x in
                      (entry.get(key) if isinstance(entry.get(key), list) else []) if isinstance(x, str)]
            if listed and (shared.get(local, 0) > 1 or local == "/"):
                # several plugins cut from one folder by explicit lists: the plugin lives in the
                # marketplace file itself, as `<marketplace.json path>:<plugin name slug>`
                vpath = f"{rel}:{slugify(name) or 'plugin'}"
                plugin_dirs.append(vpath)
                put(vpath, {"kind": "plugin", "name": name, "description": desc,
                            "author": as_name(entry.get("author")), "license": as_name(entry.get("license")),
                            "content_hash": None, "platforms": [], "_dir": False}, rel)
                for x in listed:
                    member = os.path.normpath(str(PurePosixPath(local if local != "/" else ".", x))).replace("\\", "/")
                    if member.lower().endswith("/skill.md"):
                        member = member[: -len("/SKILL.md")]
                    found.members.setdefault(member, vpath)
                continue
            rec = cands.get(local)
            if rec is not None:
                if rec.get("kind") == "plugin":
                    rec["description"] = rec.get("description") or desc
                    rec["author"] = rec.get("author") or as_name(entry.get("author"))
                    rec["license"] = rec.get("license") or as_name(entry.get("license"))
                continue
            if local != "/" and not files.is_dir(local):
                continue
            plugin_dirs.append(local)
            put(local, {"kind": "plugin", "name": name, "description": desc,
                        "author": as_name(entry.get("author")), "license": as_name(entry.get("license")),
                        "content_hash": None, "platforms": [], "_dir": True}, rel)
            continue
        gh_repo, sub = None, None
        if isinstance(srcv, dict):
            if srcv.get("source") == "github" and srcv.get("repo"):
                gh_repo = srcv["repo"]
            elif srcv.get("url"):
                gh_repo = _gh_repo_from(srcv["url"])
            sub = srcv.get("path") if isinstance(srcv.get("path"), str) else None
        elif isinstance(srcv, str):
            gh_repo = _gh_repo_from(srcv)
        if not gh_repo:
            found.skipped_web_leads += 1
            continue
        try:
            lead_id = source_id_from_url(f"https://github.com/{gh_repo}")
        except RegistryError:
            continue
        lead = found.leads.setdefault(lead_id, {"url": f"https://github.com/{gh_repo}", "names": [],
                                                "description": desc, "plugins": []})
        lead["names"].append(name)
        sub = (sub or "").strip("/").removeprefix("./").strip("/") or "/"
        lead.setdefault("plugins", []).append({"path": sub, "name": name, "description": desc,
                                              "author": as_name(entry.get("author")),
                                              "license": as_name(entry.get("license"))})
