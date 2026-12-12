@echo off
rem tools\py.cmd - tools/py for cmd.exe: the same choice of interpreter, arguments, stdin and exit code.
rem
rem   tools\py tools\registry.py find "fill in a PDF form"
rem   tools\py -m unittest
rem
rem Picks, in order:
rem   1. the repository's own environment, .venv\Scripts\python.exe (made by `tools\py tools\setup.py`);
rem   2. the first of python3, python, py -3 that actually runs and is Python 3.10 or newer - a name
rem      alone would accept the Microsoft Store stub, which is on PATH but is not an interpreter.
rem PYTHONUTF8=1 unless the caller set it. When no candidate qualifies: a message on stderr and exit
rem code 127. Siblings: tools/py (sh) and tools\py.ps1 (PowerShell) - a change to the rule goes into
rem all three. Keep this file ASCII with CRLF line endings (.gitattributes), keep delayed expansion off
rem (it would eat "!" in arguments), start nothing inside a ( ) block - a ")" among the arguments
rem would end it - and write no percent sign in these comments: cmd expands it even after rem.
setlocal DisableDelayedExpansion
if not defined PYTHONUTF8 set "PYTHONUTF8=1"
set "TOOLS_PY_PROBE=import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"

if exist "%~dp0..\.venv\Scripts\python.exe" goto venv
python3 -c "%TOOLS_PY_PROBE%" <nul >nul 2>nul && goto python3
python -c "%TOOLS_PY_PROBE%" <nul >nul 2>nul && goto python
py -3 -c "%TOOLS_PY_PROBE%" <nul >nul 2>nul && goto launcher
>&2 echo tools/py: no Python 3.10 or newer found (tried .venv, python3, python, py -3)
exit /b 127

:venv
"%~dp0..\.venv\Scripts\python.exe" %*
exit /b %ERRORLEVEL%

:python3
python3 %*
exit /b %ERRORLEVEL%

:python
python %*
exit /b %ERRORLEVEL%

:launcher
py -3 %*
exit /b %ERRORLEVEL%
