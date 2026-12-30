# Create (or remove) an isolated worktree for one automated run on the Windows PC.
# ASCII only on purpose: Windows PowerShell 5.1 reads BOM-less files as cp932.
#
#   $f = "$env:TEMP\pc_worktree.ps1"; git show origin/main:tools/pc_worktree.ps1 > $f
#   powershell -ExecutionPolicy Bypass -File $f -Name issue-216
#   powershell -ExecutionPolicy Bypass -File $f -Name issue-216 -Remove
#
# Why: the main checkout may hold someone's work, and gitignored benchmark data does not
# exist in a new worktree, so real-data tests would skip and still exit 0.
# Only PUBLIC tutorial data is copied (never linked: outputs are written next to the data).
param(
    [Parameter(Mandatory = $true)][ValidatePattern('^[a-z0-9][a-z0-9-]*$')][string]$Name,
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'

function Invoke-Git {
    & git @args
    if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') failed ($LASTEXITCODE)" }
}

$common = Invoke-Git rev-parse --path-format=absolute --git-common-dir
$main = (Resolve-Path (Split-Path $common -Parent)).Path
$wt = Join-Path $main ".claude\worktrees\auto-$Name"
$branch = "claude/pc-$Name"

if ($Remove) {
    # No --force: git refuses when tracked files are modified or untracked files remain.
    Invoke-Git -C $main worktree remove $wt
    Write-Output "removed: $wt (branch $branch is kept)"
    exit 0
}

if (Test-Path $wt) { throw "already exists: $wt" }
Invoke-Git -C $main fetch origin main
Invoke-Git -C $main worktree add -b $branch $wt origin/main

$src = Join-Path $main 'docs\benchmark\testdata'
$dst = Join-Path $wt 'docs\benchmark\testdata'
$copied = 0
if (Test-Path $src) {
    $files = @(Get-ChildItem $src -File)
    if (Test-Path "$src\m7") { $files += @(Get-ChildItem "$src\m7" -File -Recurse) }
    foreach ($f in $files) {
        $rel = $f.FullName.Substring($src.Length + 1)
        $to = Join-Path $dst $rel
        if (-not (Test-Path $to)) {
            New-Item -ItemType Directory -Force (Split-Path $to -Parent) | Out-Null
            Copy-Item $f.FullName $to
            $copied++
        }
    }
}
Write-Output "worktree: $wt"
Write-Output "branch:   $branch"
Write-Output "copied public data files: $copied"
Write-Output "python:   $main\.venv\Scripts\python.exe  (set PYTHONPATH=$wt\src)"
