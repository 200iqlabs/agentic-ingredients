# tools/py.ps1 - tools/py for PowerShell: the same choice of interpreter, arguments, stdin and exit code.
#
#   tools\py.ps1 tools/registry.py find "fill in a PDF form"
#   tools\py.ps1 -m unittest
#
# Picks, in order:
#   1. the repository's own environment, `.venv/` (made by `tools\py.ps1 tools/setup.py`):
#      `.venv/bin/python` (PowerShell on macOS or Linux), `.venv/Scripts/python.exe` (Windows);
#   2. the first of `python3`, `python`, `py -3` that actually runs and is Python 3.10 or newer - a
#      name alone would accept the Microsoft Store stub, which is on PATH but is not an interpreter.
#
# PYTHONUTF8=1 unless the caller set it, for the interpreter only: the session's own value is put back, and
# so is $OutputEncoding, which carries piped text to Python as UTF-8 for the call.
# When no candidate qualifies: a message on stderr and exit code 127. Siblings: tools/py (sh) and
# tools\py.cmd (cmd.exe) - a change to the rule goes into all three. Keep this file ASCII and runnable
# by Windows PowerShell 5.1 (no `&&`, `? :` or `??`). No param() block on purpose: every argument,
# `-m` and `-c` included, goes to Python unchanged.

$minMajor = 3
$minMinor = 10
$probe = "import sys; sys.exit(0 if sys.version_info >= ($minMajor, $minMinor) else 1)"
$root = Split-Path -Parent $PSScriptRoot

# A candidate counts only if it runs the probe; stdin closed and output discarded, like `tools/py`.
function Test-ToolsPyCandidate([string]$name, [string[]]$pre) {
    $cmd = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $cmd) { return $false }
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $cmd.Source
    $info.Arguments = (@($pre) + @('-c', ('"' + $probe + '"'))) -join ' '
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    try {
        $proc = [System.Diagnostics.Process]::Start($info)
        $proc.StandardInput.Close()
        $null = $proc.StandardOutput.ReadToEnd()
        $null = $proc.StandardError.ReadToEnd()
        $proc.WaitForExit()
        return ($proc.ExitCode -eq 0)
    } catch {
        return $false
    }
}

$exe = $null
$pre = @()
foreach ($venvPy in @((Join-Path $root '.venv/bin/python'), (Join-Path $root '.venv/Scripts/python.exe'))) {
    if (Test-Path -LiteralPath $venvPy -PathType Leaf) { $exe = $venvPy; break }
}
if ($null -eq $exe) {
    foreach ($candidate in @(@('python3'), @('python'), @('py', '-3'))) {
        $name = $candidate[0]
        $rest = @($candidate | Select-Object -Skip 1)
        if (Test-ToolsPyCandidate $name $rest) { $exe = $name; $pre = $rest; break }
    }
}
if ($null -eq $exe) {
    [Console]::Error.WriteLine("tools/py: no Python $minMajor.$minMinor or newer found (tried .venv, python3, python, py -3)")
    exit 127
}

$hadUtf8 = Test-Path Env:PYTHONUTF8
if (-not $hadUtf8) { $env:PYTHONUTF8 = '1' }
$callerEncoding = $global:OutputEncoding
try {
    if ($MyInvocation.ExpectingInput) {
        # Piped text reaches Python in $OutputEncoding, which is ASCII in Windows PowerShell 5.1, and 5.1 reads
        # only the global one. In UTF-8 mode Python reads UTF-8, so send that (no BOM) for this call only.
        if ($env:PYTHONUTF8 -eq '1') { $global:OutputEncoding = New-Object System.Text.UTF8Encoding $false }
        $input | & $exe @pre @args
    } else {
        & $exe @pre @args
    }
    $code = $LASTEXITCODE
} finally {
    $global:OutputEncoding = $callerEncoding
    if (-not $hadUtf8) { Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue }
}
exit $code
