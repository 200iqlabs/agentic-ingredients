"""tools/py.cmd and tools/py.ps1 start Python like tools/py: the same interpreter, arguments, stdin and exit code.

Each test copies the wrapper into a temporary repository root, so whether `.venv/` exists is up to the test,
not to the station. The cmd tests run only on Windows, the PowerShell tests wherever `pwsh` or `powershell`
is installed - Windows PowerShell 5.1 and PowerShell 7 each.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.ingredients.core import remove_tree

from .helpers import REAL_ROOT

ON_WINDOWS = os.name == "nt"
PWSH = shutil.which("pwsh")                 # PowerShell 7, on any system
WINDOWS_POWERSHELL = shutil.which("powershell") if ON_WINDOWS else None   # Windows PowerShell 5.1
CMD = os.environ.get("ComSpec") or shutil.which("cmd.exe")
# what an agent passes: spaces, Polish letters, and the characters cmd and PowerShell treat specially
ARGS = ["a b", "zażółć gęślą", "R&D", "50%", "^", "!", "x)y"]
SHOW = "import json, os, sys\nprint(json.dumps({'argv': sys.argv[1:], 'utf8': os.environ.get('PYTHONUTF8'), " \
       "'exe': sys.executable, 'stdin': sys.stdin.read() if sys.argv[1:] == ['stdin'] else None}))\nsys.exit(3)\n"


class WrapperCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ingredients wrappers "))   # a space, like many profile paths
        cls.show = cls.tmp / "show.py"
        cls.show.write_text(SHOW, encoding="utf-8")
        cls.empty_path = cls.tmp / "empty-path"   # PATH with no interpreter on it
        cls.empty_path.mkdir()

    @classmethod
    def tearDownClass(cls):
        try:
            remove_tree(cls.tmp)
        except OSError:
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def root(self, name: str, wrapper: str, venv: bool = False) -> Path:
        """A repository root holding tools/<wrapper> and, with venv=True, a real .venv/."""
        root = self.tmp / name
        (root / "tools").mkdir(parents=True)
        shutil.copy(REAL_ROOT / "tools" / wrapper, root / "tools" / wrapper)
        if venv:
            res = subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / ".venv")],
                                 capture_output=True)
            if res.returncode != 0:
                self.skipTest("this Python cannot make a venv: " + res.stderr.decode("utf-8", "replace")[:200])
        return root

    def env(self, **extra) -> dict:
        env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONUTF8"}
        env.update(extra)
        return env

    def shown(self, res: subprocess.CompletedProcess) -> dict:
        out = res.stdout.decode("utf-8", "replace")
        line = next((ln for ln in out.splitlines() if ln.startswith("{")), None)
        self.assertIsNotNone(line, f"no output from Python; stdout={out!r} stderr={res.stderr!r}")
        return json.loads(line)

    @staticmethod
    def venv_python(root: Path) -> Path:
        return root / ".venv" / ("Scripts/python.exe" if ON_WINDOWS else "bin/python")

    def same_file(self, a, b) -> bool:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


@unittest.skipUnless(ON_WINDOWS and CMD, "cmd.exe exists only on Windows")
class CmdWrapper(WrapperCase):
    def run_cmd(self, root: Path, line: str, **env) -> subprocess.CompletedProcess:
        # the line exactly as typed at the cmd prompt; /s keeps its quotes as they are
        return subprocess.run(f'"{CMD}" /d /s /c "{line}"', cwd=root, env=self.env(**env), capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=120)

    def quoted(self) -> str:
        return " ".join(f'"{a}"' for a in ARGS) + ' ""'

    def test_the_venv_first_with_every_argument_and_the_exit_code(self):
        root = self.root("cmd-venv", "py.cmd", venv=True)
        res = self.run_cmd(root, f'tools\\py "{self.show}" {self.quoted()}')
        got = self.shown(res)
        self.assertEqual(res.returncode, 3)
        self.assertEqual(got["argv"], ARGS + [""])
        self.assertEqual(got["utf8"], "1")
        self.assertTrue(self.same_file(got["exe"], self.venv_python(root)), got["exe"])

    def test_without_a_venv_a_python_from_path_and_the_callers_utf8_setting_wins(self):
        root = self.root("cmd-path", "py.cmd")
        res = self.run_cmd(root, f'tools\\py.cmd "{self.show}" {self.quoted()}', PYTHONUTF8="0")
        got = self.shown(res)
        self.assertEqual((res.returncode, got["argv"], got["utf8"]), (3, ARGS + [""], "0"))

    def test_stdin_reaches_python(self):
        root = self.root("cmd-stdin", "py.cmd")
        res = self.run_cmd(root, f'echo hello| tools\\py "{self.show}" stdin')
        self.assertEqual(self.shown(res)["stdin"].strip(), "hello")

    def test_no_interpreter_exit_127_with_a_message(self):
        root = self.root("cmd-none", "py.cmd")
        res = self.run_cmd(root, f'tools\\py "{self.show}"', PATH=str(self.empty_path))
        self.assertEqual(res.returncode, 127)
        self.assertIn("no Python 3.10 or newer found", res.stderr.decode("utf-8", "replace"))


@unittest.skipUnless(PWSH, "no PowerShell 7 (pwsh) on this station")
class PowerShellWrapper(WrapperCase):
    shell = PWSH

    def run_ps(self, root: Path, script: str, **env) -> subprocess.CompletedProcess:
        return subprocess.run([self.shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-Command", script], cwd=root, env=self.env(**env), capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=120)

    def quoted(self) -> str:
        return " ".join(f"'{a}'" for a in ARGS)

    def test_the_venv_first_with_every_argument_and_the_exit_code(self):
        root = self.root("ps-venv", "py.ps1", venv=True)
        res = self.run_ps(root, f"& tools/py '{self.show}' {self.quoted()}; exit $LASTEXITCODE")
        got = self.shown(res)
        self.assertEqual(res.returncode, 3)
        self.assertEqual(got["argv"], ARGS)
        self.assertEqual(got["utf8"], "1")
        self.assertTrue(self.same_file(got["exe"], self.venv_python(root)), got["exe"])

    def test_without_a_venv_a_python_from_path_and_the_session_keeps_its_utf8_setting(self):
        root = self.root("ps-path", "py.ps1")
        res = self.run_ps(root, f"& tools/py.ps1 '{self.show}' {self.quoted()}; "
                                f"Write-Output \"after=[$env:PYTHONUTF8]\"; exit $LASTEXITCODE")
        got = self.shown(res)
        self.assertEqual((res.returncode, got["argv"], got["utf8"]), (3, ARGS, "1"))
        self.assertIn("after=[]", res.stdout.decode("utf-8", "replace"))   # set for Python only
        res = self.run_ps(root, f"& tools/py.ps1 '{self.show}'; exit $LASTEXITCODE", PYTHONUTF8="0")
        self.assertEqual(self.shown(res)["utf8"], "0")

    def test_pipeline_input_reaches_python(self):
        root = self.root("ps-stdin", "py.ps1")
        res = self.run_ps(root, f"$before = $OutputEncoding.WebName; 'hello','zażółć' | & tools/py '{self.show}' stdin; "
                                f"$code = $LASTEXITCODE; Write-Output \"enc=$before,$($OutputEncoding.WebName)\"; exit $code")
        self.assertEqual(self.shown(res)["stdin"].split(), ["hello", "zażółć"])   # UTF-8 in 5.1 too
        enc = next(ln for ln in res.stdout.decode("utf-8", "replace").splitlines() if ln.startswith("enc="))
        before, after = enc[4:].split(",")
        self.assertEqual(before, after)   # the session's own pipeline encoding is back

    def test_no_interpreter_exit_127_with_a_message(self):
        root = self.root("ps-none", "py.ps1")
        res = self.run_ps(root, f"& tools/py '{self.show}'; exit $LASTEXITCODE", PATH=str(self.empty_path))
        self.assertEqual(res.returncode, 127)
        self.assertIn("no Python 3.10 or newer found", res.stderr.decode("utf-8", "replace"))


@unittest.skipUnless(WINDOWS_POWERSHELL, "Windows PowerShell 5.1 exists only on Windows")
class WindowsPowerShellWrapper(PowerShellWrapper):
    shell = WINDOWS_POWERSHELL


if __name__ == "__main__":
    unittest.main()
