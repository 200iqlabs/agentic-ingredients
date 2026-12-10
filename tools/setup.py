"""Prepare this station: `tools/py tools/setup.py`.

Creates the repository's own environment `.venv/` with the packages in requirements.txt
(PyYAML, numpy), then checks the local Ollama server and the configured embedding model.
Uses the standard library only, so it runs on a bare interpreter. Downloads nothing but the
Python packages; the embedding model is never pulled here - the command to pull it is printed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / ".venv"


def venv_python() -> Path | None:
    for candidate in (VENV / "bin" / "python", VENV / "Scripts" / "python.exe"):
        if candidate.exists():
            return candidate
    return None


def run(cmd: list[str]) -> int:
    print("  $ " + " ".join(cmd))
    return subprocess.run(cmd).returncode


def read_config_value(section: str, key: str, name: str = "config.yaml") -> str | None:
    """Read `key:` under `section:` from a config file without PyYAML (it may not exist yet)."""
    current = None
    if not (ROOT / name).exists():
        return None
    for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            current = line.split(":", 1)[0].strip()
            continue
        if current == section and line.strip().startswith(key + ":"):
            return line.split(":", 1)[1].strip().strip('"')
    return None


def main() -> int:
    print("1. Python environment (.venv)")
    py = venv_python()
    if py is None:
        try:
            # Debian/Ubuntu ship python3 with `venv` but without `ensurepip`: `-m venv` would then fail
            # half-way and leave a .venv without pip, which tools/py would start from then on
            import ensurepip  # noqa: F401
            import venv  # noqa: F401
        except ImportError:
            print("  This Python cannot make an environment with pip (no `venv` or `ensurepip` module). "
                  "On Debian/Ubuntu: sudo apt install python3-venv")
            return 1
        made = not VENV.exists()
        if run([sys.executable, "-m", "venv", str(VENV)]) != 0:
            if made:
                shutil.rmtree(VENV, ignore_errors=True)  # no half-made .venv for tools/py to pick
            print("  Could not create .venv (on Debian/Ubuntu: sudo apt install python3-venv python3-pip)")
            return 1
        py = venv_python()
        if py is None:
            print("  .venv was created but holds no interpreter")
            return 1
    else:
        print(f"  {VENV.name}/ exists")
        if subprocess.run([str(py), "-m", "pip", "--version"], capture_output=True).returncode != 0:
            # made without pip - e.g. by an earlier run on Debian/Ubuntu before python3-venv was installed
            print("  .venv has no pip - adding it")
            if run([str(py), "-m", "ensurepip", "--default-pip"]) != 0:
                print("  This Python cannot add pip (no `ensurepip`). On Debian/Ubuntu: sudo apt install "
                      "python3-venv, then run setup again - or delete .venv/ and run it again")
                return 1
    if run([str(py), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
            "-r", str(ROOT / "requirements.txt")]) != 0:
        print("  pip install failed - see the message above")
        return 1
    check = subprocess.run([str(py), "-c", "import yaml, numpy; print(yaml.__version__, numpy.__version__)"],
                           capture_output=True, text=True, encoding="utf-8")
    if check.returncode != 0:
        print("  PyYAML or numpy does not import:\n" + check.stderr)
        return 1
    print(f"  PyYAML {check.stdout.split()[0]}, numpy {check.stdout.split()[1]} - tools/py now starts {py.relative_to(ROOT)}")

    print("2. Ollama and the embedding model")
    url = read_config_value("embedding", "ollama_url") or "http://127.0.0.1:11434"
    model = (os.environ.get("INGREDIENTS_EMBED_MODEL")
             or read_config_value("embedding", "model", "config.local.yaml")
             or read_config_value("embedding", "model"))
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/tags", timeout=5) as resp:
            tags = [m.get("name") for m in json.loads(resp.read()).get("models", [])]
    except (urllib.error.URLError, OSError):
        print(f"  No Ollama server at {url}. Install Ollama (https://ollama.com/download), then start it: ollama serve")
        print("  Searching (`find`, `index`, `classify`) needs it; everything else works without it.")
        print("  The search index itself can be downloaded already: tools/py tools/registry.py fetch-index")
        return 0
    if model in tags or f"{model}:latest" in tags:
        print(f"  Ollama answers, model {model} is present")
    else:
        print(f"  Ollama answers, but model {model} is not on this station. Pull it: ollama pull {model}")
        print("  (or name a tag you have in config.local.yaml - embedding: / model: <tag>; present: " + ", ".join(sorted(t for t in tags if t)) + ")")
    print("Ready. Next: tools/py tools/registry.py fetch-index - downloads the published search index "
          "(computing it here takes about two hours: tools/py tools/registry.py index)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
