# Create (or remove) an isolated worktree for one automated run on the Windows PC.
# ASCII only on purpose: Windows PowerShell 5.1 reads BOM-less files as cp932.
#
#   $f = "$env:TEMP\pc_worktree.ps1"; git show origin/main:tools/pc_worktree.ps1 > $f
#   powershell -ExecutionPolicy Bypass -File $f -Name issue-216
#   powershell -ExecutionPolicy Bypass -File $f -Name issue-216 -Remove
#   (run -Remove from a shell that has never been inside the worktree: Windows cannot
#    delete a folder that is some process's current directory)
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
    # git deletes gitignored files without a refusal, and refinement outputs are gitignored.
    # Refuse here instead, so that nobody's .gpx disappears silently.
    if (Test-Path $wt) {
        $out = @(Get-ChildItem $wt -Directory -Recurse -Force |
            Where-Object { $_.Name -in 'tsumugin_gpx', 'results', 'workbench_out' } |
            Where-Object { @(git -C $wt ls-files --others --ignored --exclude-standard -- $_.FullName).Count -gt 0 })
        if ($out.Count -gt 0) {
            throw "refinement outputs remain, move them out first: $($out.FullName -join '; ')"
        }
    }
    # Windows refuses to rename a folder while any process has it, or a subfolder, as its
    # current directory. Check that BEFORE git deletes anything: a half-done removal
    # unregisters the worktree but leaves files that -Remove cannot clean up.
    if (Test-Path $wt) {
        $probe = "$wt.in-use-check"
        try { [IO.Directory]::Move($wt, $probe) }
        catch { throw "in use by another process, nothing was removed: $wt" }
        [IO.Directory]::Move($probe, $wt)
    }
    # No --force: git refuses when tracked files are modified or untracked files remain.
    $entry = "worktree $($wt -replace '\\', '/')"
    if ((Invoke-Git -C $main worktree list --porcelain) -contains $entry) {
        & git -C $main worktree remove $wt
        $code = $LASTEXITCODE
        if ((Invoke-Git -C $main worktree list --porcelain) -contains $entry) {
            throw "git worktree remove refused ($code): $wt"
        }
    }
    # git may unregister the worktree but leave the folder when it is in use.
    if (Test-Path $wt) {
        if (@(Get-ChildItem $wt -Force).Count -gt 0) { throw "not empty, check by hand: $wt" }
        Remove-Item $wt
    }
    Write-Output "removed: $wt (branch $branch is kept)"
    exit 0
}

if (Test-Path $wt) { throw "already exists: $wt" }
Invoke-Git -C $main fetch origin main
# -Remove keeps the branch, so a second run for the same name finds it here.
$ref = "refs/heads/$branch"
& git -C $main show-ref --verify --quiet $ref
$ahead = 0
if ($LASTEXITCODE -eq 0) { $ahead = [int](Invoke-Git -C $main rev-list --count "origin/main..$ref") }
if ($ahead -eq 0) {
    # New, or everything on it is already in origin/main: resetting it (-B) loses nothing.
    Invoke-Git -C $main worktree add -B $branch $wt origin/main
} else {
    # Never reset unmerged commits. Continue from them, and say so.
    $behind = [int](Invoke-Git -C $main rev-list --count "$ref..origin/main")
    Invoke-Git -C $main worktree add $wt $branch
    Write-Output "RESUMED existing branch: $ahead commit(s) not on origin/main, $behind commit(s) behind it"
}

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
