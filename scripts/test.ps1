# SPDX-License-Identifier: Apache-2.0
# Run every test module on Windows against an unpacked official FreeCAD build, one process per module (scripts/test.sh
# explains why), each in a throw-away FreeCAD user home.
#
#   scripts/test.ps1 -FreeCAD C:\path\to\unpacked\freecad [-Modules test_a,test_b] [-Part 1 -Of 2]
#
# -Part / -Of run one share of the modules, so CI can split them over several machines.
param([Parameter(Mandatory)][string]$FreeCAD, [string[]]$Modules = @(), [int]$Part = 1, [int]$Of = 1,
      [int]$ModuleTimeout = 900)

$cmd = (Get-ChildItem $FreeCAD -Recurse -Filter freecadcmd.exe | Select-Object -First 1).FullName
if (-not $cmd) { throw "no freecadcmd.exe under $FreeCAD" }
$root = Split-Path $PSScriptRoot
$scratch = Join-Path ($env:RUNNER_TEMP ?? $env:TEMP) "oscar-test"
Set-Location $root
$env:PYTHONUTF8 = "1"; $env:PYTHONDONTWRITEBYTECODE = "1"
$env:OSCAR_ALLOW_CODE = "1"   # scripts are off by default and asked about per call; the suite runs them unasked
$env:OSCAR_CREDENTIAL_STORE = "memory"
$run = "$root\tests\run.py" -replace '\\', '/'
# FreeCAD 26.3 has no launcher in its top folder, and its bin\freecadcmd.exe does not find Qt's plugins by itself: the
# first test that makes a QApplication then stops at a fatal error box nobody can close
$offscreen = Get-ChildItem $FreeCAD -Recurse -Filter qoffscreen.dll | Select-Object -First 1
if (-not $offscreen) { throw "no Qt offscreen plugin under $FreeCAD" }
$env:QT_PLUGIN_PATH = Split-Path $offscreen.DirectoryName

function Invoke-Module([string]$module, [string]$sandbox) {
  New-Item -ItemType Directory -Force "$sandbox\fchome\Mod" | Out-Null
  cmd /c mklink /J "$sandbox\fchome\Mod\Oscar" "$root" | Out-Null
  $env:FREECAD_USER_HOME = "$sandbox\fchome"; $env:OSCAR_TEST_MODULES = $module
  $env:OSCAR_AI_SETTINGS = "$sandbox\settings.json"; $env:OSCAR_PROJECTS_DIR = "$sandbox\projects"
  $env:OSCAR_LOG_DIR = "$sandbox\logs"; $env:OSCAR_CACHE_DIR = "$sandbox\cache"; $env:OSCAR_DOWNLOAD_DIR = "$sandbox\downloads"
  # freecadcmd sometimes aborts in its own Qt/CRT teardown (0xC0000409) AFTER the tests
  # finished, and any output redirection around the native call hangs it. So the runner
  # writes its own verdict: a tiny os._exit shim records run.py's exit code in verdict.txt.
  # The TESTS stay the verdict: 0 = green even when the process exit is poisoned, 1 = real
  # failures, a MISSING verdict = crashed mid-run and is retried once by the caller.
  $verdict = "$sandbox\verdict.txt"
  Remove-Item $verdict -ErrorAction SilentlyContinue
  $pyv = $verdict -replace '\\', '/'
  # a module that hangs is stopped and named, instead of using up the job's whole time
  $began = Get-Date
  $watchdog = Start-ThreadJob -ArgumentList (Resolve-Path $FreeCAD).Path, $began, $ModuleTimeout -ScriptBlock {
    param($folder, $since, $limit)
    Start-Sleep -Seconds $limit
    Get-Process freecadcmd -ErrorAction SilentlyContinue |
      Where-Object { $_.Path -like "$folder*" -and $_.StartTime -ge $since } | Stop-Process -Force
  }
  & $cmd -c "import os, sys; _r = os._exit; os._exit = lambda c: (open('$pyv', 'w').write(str(c)), _r(c))[-1]; sys.argv=['run.py']; __file__='$run'; exec(open(__file__, encoding='utf-8').read())"
  $code = $LASTEXITCODE
  $script:hung = ((Get-Date) - $began).TotalSeconds -ge $ModuleTimeout
  Remove-Job $watchdog -Force
  if ($script:hung) { Write-Host "::error::$module was stopped after $ModuleTimeout s" }
  if ($code -eq 0) { return $true }
  if (Test-Path $verdict) {
    $v = (Get-Content $verdict)[0]
    if ($v -eq "0") {
      Write-Host "::warning::$module finished green (verdict 0) but exited $code - freecadcmd teardown abort, counted as pass"
      return $true
    }
    return $false   # the tests themselves reported failures: a real red
  }
  return $false       # no verdict: the process died before finishing - retried by the caller
}

if (-not $Modules) { $Modules = Get-ChildItem "tests\test_*.py" | ForEach-Object { $_.BaseName } }
$Modules = @(for ($i = $Part - 1; $i -lt $Modules.Count; $i += $Of) { $Modules[$i] })
Write-Host "$($Modules.Count) modules (part $Part of $Of)"
$failed = @()
foreach ($m in $Modules) {
  # Invoke-Module's output is the process's own stdout followed by its verdict: take the verdict
  $ok = @(Invoke-Module $m "$scratch\$m")[-1]
  if (-not $ok -and $script:hung) { $failed += $m }
  elseif (-not $ok) {
    Write-Host "::warning::$m exited non-zero without a green verdict - retrying once in a fresh sandbox"
    $ok = @(Invoke-Module $m "$scratch\$m-retry")[-1]
    if (-not $ok) { $failed += $m }
  }
}
if ($failed.Count -gt 0) { throw "failed modules: $($failed -join ', ')" }
