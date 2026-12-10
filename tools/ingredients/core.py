"""Shared ground of the registry tools: paths, config, taxonomy, ids, YAML and JSONL I/O.

Every other module imports from here; nothing here talks to the network or to Ollama.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import yaml


class RegistryError(Exception):
    """An error the CLI reports in one line and exits 1 on."""


# --- YAML without implicit timestamps -------------------------------------------------
# Dates stay strings ("2026-12-06") both ways, so a record loads and dumps unchanged.

# The C loader (libyaml) reads the ~3k source files about 8x faster; same results, same resolvers.
class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    pass


class _Dumper(yaml.SafeDumper):
    pass


# YAML 1.1 also reads `on`, `off`, `yes`, `no` as booleans; the contract uses `on:` as a key
# (scans, discovered), so only `true` and `false` are booleans here.
_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")

for _cls in (_Loader, _Dumper):
    _cls.yaml_implicit_resolvers = {
        k: [(tag, rx) for tag, rx in v if tag not in ("tag:yaml.org,2002:timestamp", "tag:yaml.org,2002:bool")]
        for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    _cls.add_implicit_resolver("tag:yaml.org,2002:bool", _BOOL, list("tTfF"))


def _str_presenter(dumper: yaml.SafeDumper, data: str):
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


def _list_presenter(dumper: yaml.SafeDumper, data: list):
    flow = all(not isinstance(v, (dict, list)) for v in data)
    return dumper.represent_sequence("tag:yaml.org,2002:seq", data, flow_style=flow)


def _dict_presenter(dumper: yaml.SafeDumper, data: dict):
    # small leaf mappings (popularity, discovered) stay on one line; others are blocks
    flow = len(data) <= 3 and all(not isinstance(v, (dict, list)) for v in data.values()) \
        and all(len(str(v)) < 60 for v in data.values())
    return dumper.represent_mapping("tag:yaml.org,2002:map", data.items(), flow_style=flow)


_Dumper.add_representer(str, _str_presenter)
_Dumper.add_representer(list, _list_presenter)
_Dumper.add_representer(dict, _dict_presenter)


def load_yaml(path: Path) -> Any:
    with open(path, encoding="utf-8") as fh:
        return yaml.load(fh, Loader=_Loader)


def loads_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_Loader)


def dump_yaml(data: Any) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)


def write_text(path: Path, text: str) -> None:
    """Write UTF-8 with LF line endings on every system."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def remove_tree(path: Path) -> None:
    """shutil.rmtree that also deletes read-only files: git writes its objects read-only, and Windows
    refuses to delete a read-only file, so a second harvest of a cloned source would fail there."""
    def make_writable(func, p, exc):
        exc = exc if isinstance(exc, BaseException) else exc[1]   # onexc gets the error, onerror exc_info
        if not isinstance(exc, PermissionError):
            raise exc
        os.chmod(p, os.stat(p).st_mode | stat.S_IWRITE)
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=make_writable)
    else:
        shutil.rmtree(path, onerror=make_writable)


# --- JSONL ------------------------------------------------------------------------------

def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise RegistryError(f"{path}:{n}: not valid JSON ({exc.msg})") from exc
    return rows


def dumps_line(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(", ", ": "))


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    write_text(path, "".join(dumps_line(r) + "\n" for r in rows))


def append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(dumps_line(row) + "\n")


# --- dates ------------------------------------------------------------------------------

def today() -> str:
    """Today's date; INGREDIENTS_TODAY pins it (tests)."""
    return os.environ.get("INGREDIENTS_TODAY") or _dt.date.today().isoformat()


DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# --- repository -------------------------------------------------------------------------

def find_root() -> Path:
    env = os.environ.get("INGREDIENTS_ROOT")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parents[2]


@dataclass
class Repo:
    root: Path
    config: dict = field(default_factory=dict)
    taxonomy: dict = field(default_factory=dict)

    @classmethod
    def open(cls, root: Path | None = None) -> "Repo":
        root = (root or find_root()).resolve()
        cfg_path, tax_path = root / "config.yaml", root / "taxonomy.yaml"
        for p in (cfg_path, tax_path):
            if not p.exists():
                raise RegistryError(f"{p.name} not found in {root}")
        return cls(root=root, config=load_yaml(cfg_path) or {}, taxonomy=load_yaml(tax_path) or {})

    # paths
    def path(self, key: str) -> Path:
        return self.root / self.config["paths"][key]

    def limit(self, key: str) -> int:
        return int(self.config["limits"][key])

    # embedding model tag, with the station override
    @property
    def model(self) -> str:
        emb = self.config["embedding"]
        env = os.environ.get(emb.get("env_override", "INGREDIENTS_EMBED_MODEL"))
        if env:
            return env
        # A station keeps its own tag in config.local.yaml (outside git), so nobody has to export a variable.
        local = self.root / "config.local.yaml"
        if local.exists():
            station = ((load_yaml(local) or {}).get("embedding") or {}).get("model")
            if station:
                return str(station)
        return emb["model"]

    # vocabularies
    def vocab(self, name: str) -> list[str]:
        value = self.taxonomy.get(name)
        if isinstance(value, dict):
            return list(value)
        return list(value or [])


# --- identity ---------------------------------------------------------------------------

GH_ID_RE = re.compile(r"^gh:[a-z0-9_.-]+/[a-z0-9_.-]+$")
WEB_ID_RE = re.compile(r"^web:[a-z0-9.-]+\.[a-z]{2,}(/[a-z0-9][a-z0-9-]*)?$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def slugify(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-")


def source_id_from_url(url: str, slug: str | None = None) -> str:
    """Derive the source id from a URL; the same place always gets the same id."""
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        raise RegistryError(f"cannot read a host from URL: {url}")
    if host == "github.com":
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2:
            raise RegistryError(f"a GitHub source URL needs owner and repository: {url}")
        owner, repo = parts[0].lower(), parts[1].lower()
        if repo.endswith(".git"):
            repo = repo[:-4]
        return f"gh:{owner}/{repo}"
    if slug:
        slug = slugify(slug)
        if not slug:
            raise RegistryError("empty --slug")
        return f"web:{host}/{slug}"
    return f"web:{host}"


def normalise_source_id(sid: str) -> str:
    """Canonical spelling of a source id: lower-case; a web path of several segments becomes one slug
    (`web:developers.openai.com/codex/plugins` -> `web:developers.openai.com/codex-plugins`)."""
    if not isinstance(sid, str):
        return sid
    sid = sid.strip()
    if sid.startswith("gh:"):
        return sid.lower()
    if sid.startswith("web:"):
        rest = sid[4:].strip().lower()
        domain, _, path = rest.partition("/")
        if domain.startswith("www."):
            domain = domain[4:]
        slug = slugify(path)
        return f"web:{domain}/{slug}" if slug else f"web:{domain}"
    return sid


def check_source_id(sid: str) -> None:
    if not (GH_ID_RE.match(sid) or WEB_ID_RE.match(sid)):
        raise RegistryError(f"not a source id: {sid!r} (expected gh:<owner>/<repo> or web:<domain>[/<slug>])")


def _source_rel(sid: str) -> Path:
    check_source_id(sid)
    scheme, rest = sid.split(":", 1)
    if scheme == "gh":
        owner, repo = rest.split("/", 1)
        return Path("gh") / owner / repo
    domain, _, slug = rest.partition("/")
    return Path("web") / (f"{domain}--{slug}" if slug else domain)


def source_file(repo: Repo, sid: str) -> Path:
    return repo.path("sources") / (str(_source_rel(sid)) + ".yaml")


def ingredients_file(repo: Repo, sid: str) -> Path:
    return repo.path("ingredients") / (str(_source_rel(sid)) + ".jsonl")


def split_ingredient_id(iid: str) -> tuple[str, str]:
    if "#" not in iid:
        raise RegistryError(f"not an ingredient id (no '#'): {iid}")
    sid, path = iid.split("#", 1)
    check_source_id(sid)
    if not path:
        raise RegistryError(f"empty path in ingredient id: {iid}")
    return sid, path


def source_id_from_file(repo: Repo, path: Path) -> str:
    """Inverse of source_file / ingredients_file, used by validate."""
    base = repo.path("sources") if path.suffix == ".yaml" else repo.path("ingredients")
    rel = path.relative_to(base).with_suffix("")
    parts = rel.parts
    if parts[0] == "gh" and len(parts) == 3:
        return f"gh:{parts[1]}/{parts[2]}"
    if parts[0] == "web" and len(parts) == 2:
        domain, _, slug = parts[1].partition("--")
        return f"web:{domain}/{slug}" if slug else f"web:{domain}"
    raise RegistryError(f"file outside the layout: {path}")


def csv_list(value: str | None) -> list[str]:
    if value is None:
        return []
    return [v.strip() for v in value.split(",") if v.strip()]
