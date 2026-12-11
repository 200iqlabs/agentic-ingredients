"""Test fixtures: a registry in a temporary folder, a fake Ollama server, a fake upstream repository."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tools.ingredients.core import Repo, dump_yaml, load_yaml, remove_tree

REAL_ROOT = Path(__file__).resolve().parents[2]
FAKE_MODEL = "fake-embed:test"
DIM = 128


def fake_vector(text: str) -> list[float]:
    """Bag of hashed words: texts sharing words get similar vectors."""
    vec = [0.0] * DIM
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word in {"title", "text", "task", "search", "result", "query", "none", "domains", "tags", "platforms"}:
            continue
        h = int(hashlib.md5(word.encode()).hexdigest(), 16)
        vec[h % DIM] += 1.0
    vec[0] += 0.01
    return vec


class FakeOllama:
    """A local HTTP server answering /api/tags and /api/embed like Ollama does."""

    def __init__(self, models=(FAKE_MODEL,)):
        self.models = list(models)
        self.embedded = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/tags":
                    self._send(200, {"models": [{"name": m} for m in outer.models]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path != "/api/embed" or data.get("model") not in outer.models:
                    self._send(404, {"error": f"model '{data.get('model')}' not found"})
                    return
                texts = data["input"] if isinstance(data["input"], list) else [data["input"]]
                outer.embedded += len(texts)
                self._send(200, {"embeddings": [fake_vector(t) for t in texts]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class RegistryCase(unittest.TestCase):
    """Each test gets its own registry root with the real taxonomy and config."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ingredients-test-"))
        self.root = self.tmp / "registry"
        self.root.mkdir()
        shutil.copy(REAL_ROOT / "taxonomy.yaml", self.root / "taxonomy.yaml")
        cfg = load_yaml(REAL_ROOT / "config.yaml")
        cfg["embedding"]["model"] = FAKE_MODEL
        cfg["embedding"]["dimensions"] = DIM
        (self.root / "config.yaml").write_text(dump_yaml(cfg), encoding="utf-8")
        self._env = {k: os.environ.get(k) for k in ("INGREDIENTS_ROOT", "INGREDIENTS_EMBED_MODEL", "INGREDIENTS_TODAY")}
        os.environ["INGREDIENTS_ROOT"] = str(self.root)
        os.environ.pop("INGREDIENTS_EMBED_MODEL", None)
        os.environ["INGREDIENTS_TODAY"] = "2026-12-06"
        self.repo = Repo.open(self.root)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            remove_tree(self.tmp)               # clones hold read-only git objects, which Windows keeps otherwise
        except OSError:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def use_ollama(self, server: FakeOllama):
        cfg = load_yaml(self.root / "config.yaml")
        cfg["embedding"]["ollama_url"] = server.url
        (self.root / "config.yaml").write_text(dump_yaml(cfg), encoding="utf-8")
        self.repo = Repo.open(self.root)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_upstream(base: Path) -> Path:
    """A git repository with every layout the harvester recognises."""
    up = base / "upstream"
    long = " ".join(["Detailed instructions for the agent."] * 10)
    write(up / "README.md", "# Kit\n\nA kit.\n")
    write(up / "skills/pdf/SKILL.md",
          f"---\nname: pdf\ndescription: Fill in PDF forms and extract text from PDF files.\n---\n\n{long}\n")
    write(up / "skills/pdf/agents/grader.md", "---\nname: grader\ndescription: inside a skill\n---\nbody\n")
    write(up / "plugins/review/.claude-plugin/plugin.json",
          json.dumps({"name": "review-kit", "description": "Code review plugin", "author": {"name": "Acme"},
                      "license": "MIT"}))
    write(up / "plugins/review/agents/security-reviewer.md",
          f"---\nname: security-reviewer\ndescription: Reviews code for security vulnerabilities.\n---\n{long}\n")
    write(up / "plugins/review/agents/notes.md", "No front matter, so not an agent.\n")
    write(up / "plugins/review/commands/review.md", f"# Review\n\nRun a code review of the diff.\n\n{long}\n")
    write(up / "plugins/review/skills/checklist/SKILL.md",
          f"---\nname: checklist\ndescription: 'Review checklist: broken: yaml: here'\n---\n{long}\n")
    write(up / "plugins/review/hooks/hooks.json", json.dumps({"hooks": {"PreToolUse": [], "Stop": []}}))
    write(up / "plugins/review/.mcp.json", json.dumps({"mcpServers": {"github": {"command": "x"}}}))
    write(up / ".claude-plugin/marketplace.json", json.dumps({"name": "m", "plugins": [
        {"name": "review-kit", "source": "./plugins/review", "description": "from marketplace"},
        {"name": "outside", "source": {"source": "github", "repo": "Other/Plugin"}, "description": "External one"},
        {"name": "web-only", "source": {"source": "url", "url": "https://example.com/x.git"}},
    ]}))
    write(up / "big/agents/huge.md", "---\nname: huge\ndescription: too big\n---\n" + "x" * 2_000_000)
    outside = base / "secret.txt"
    write(outside, "---\nname: leak\ndescription: must never be read\n---\n")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@e")

    def run(*cmd: str, stdin: bytes | None = None) -> str:
        return subprocess.run(cmd, cwd=up, check=True, env=env, capture_output=True, input=stdin).stdout.decode().strip()

    run("git", "init", "-q", "-b", "main")
    run("git", "add", "-A")
    # commands/leak.md: a symbolic link to a file outside the repository. Written into the index directly
    # (mode 120000, what `git add` stores for a link): os.symlink needs Developer Mode on Windows. A clone
    # makes it a link on macOS and Linux and, with core.symlinks=false, a plain file on Windows.
    blob = run("git", "hash-object", "-w", "--stdin", stdin=outside.as_posix().encode())
    run("git", "update-index", "--add", "--cacheinfo", f"120000,{blob},commands/leak.md")
    run("git", "commit", "-q", "-m", "init")
    return up


# A path longer than Windows' 260 characters (MAX_PATH) even relative to the repository root.
LONG_SKILL = "skills/" + "/".join(["d" * 90, "e" * 90, "f" * 90]) + "/deep"
# path in the repository -> the text there: every one a file Windows cannot check out as it is
HOSTILE_FILES = {
    f"{LONG_SKILL}/SKILL.md": "---\nname: deep\ndescription: A skill whose path is longer than 260 characters.\n---\nbody\n",
    "skills/aux/SKILL.md": "---\nname: aux\ndescription: A skill in a folder named like the AUX device.\n---\nbody\n",
    "agents/con.md": "---\nname: con\ndescription: An agent in a file named like the CON device.\n---\nbody\n",
    "agents/review:strict.md": "---\nname: review-strict\ndescription: An agent with a colon in its file name.\n---\n",
    "skills/Pdf/SKILL.md": "---\nname: pdf-upper\ndescription: The folder named with a capital P.\n---\nbody\n",
    "skills/pdf/SKILL.md": "---\nname: pdf-lower\ndescription: The folder named in lower case.\n---\nbody\n",
    "agents/Helper.md": "---\nname: helper-upper\ndescription: The file named with a capital H.\n---\nbody\n",
    "agents/helper.md": "---\nname: helper-lower\ndescription: The file named in lower case.\n---\nbody\n",
}


def make_hostile_upstream(base: Path) -> Path:
    """A git repository holding HOSTILE_FILES: on Windows `git clone` stops at `aux` and `:` ("invalid path"),
    at the long path without core.longpaths ("Filename too long"), and keeps one file of each pair that
    differs only in case. Built from git's plumbing, so none of these files is ever written to a disk."""
    up = base / "hostile"
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@e")

    def run(*cmd: str, stdin: bytes | None = None) -> str:
        return subprocess.run(cmd, cwd=up, check=True, env=env, capture_output=True, input=stdin).stdout.decode().strip()

    up.mkdir(parents=True)
    run("git", "init", "-q", "-b", "main")
    for path, text in HOSTILE_FILES.items():
        blob = run("git", "hash-object", "-w", "--stdin", stdin=text.encode("utf-8"))
        # Git for Windows refuses such paths in the index unless core.protectNTFS is off
        run("git", "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
    run("git", "commit", "-q", "-m", "paths Windows cannot check out")
    return up
