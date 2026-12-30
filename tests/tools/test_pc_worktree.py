"""``tools/pc_worktree.ps1`` を使い捨ての git リポジトリで実際に走らせる。

PowerShell が無い環境では skip になる (GitHub の ubuntu ランナーには ``pwsh`` がある)。
Windows だけの挙動 (使用中フォルダの rename 拒否) はここでは確かめられない。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "pc_worktree.ps1"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")

pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="PowerShell が無い")

BRANCH = "claude/pc-issue-1"


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "t"
        env[f"GIT_{role}_EMAIL"] = "t@example.invalid"
    return env


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=_env(), capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _commit(cwd: Path, name: str) -> str:
    (cwd / name).write_text(name, encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "-c", "commit.gpgsign=false", "commit", "-qm", name)
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    main = tmp_path / "main"
    _git(tmp_path, "init", "-q", "-b", "main", str(main))
    _git(main, "remote", "add", "origin", str(origin))
    _commit(main, "a.txt")
    _git(main, "push", "-q", "origin", "main")
    return main


def _run(repo: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    cmd = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT)]
    return subprocess.run(
        [*cmd, "-Name", "issue-1", *extra], cwd=repo, env=_env(), capture_output=True, text=True
    )


def _ok(done: subprocess.CompletedProcess[str]) -> str:
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _worktree(repo: Path) -> Path:
    return repo / ".claude" / "worktrees" / "auto-issue-1"


def test_create_remove_then_create_again_starts_from_latest_main(repo: Path) -> None:
    _ok(_run(repo))
    _ok(_run(repo, "-Remove"))
    assert not _worktree(repo).exists()
    latest = _commit(repo, "b.txt")
    _git(repo, "push", "-q", "origin", "main")

    _ok(_run(repo))

    assert _git(_worktree(repo), "rev-parse", "HEAD") == latest
    assert _git(_worktree(repo), "branch", "--show-current") == BRANCH


def test_unmerged_work_on_the_kept_branch_is_resumed_and_reported(repo: Path) -> None:
    _ok(_run(repo))
    work = _commit(_worktree(repo), "work.txt")
    _ok(_run(repo, "-Remove"))
    _commit(repo, "b.txt")
    _git(repo, "push", "-q", "origin", "main")

    out = _ok(_run(repo))

    assert _git(_worktree(repo), "rev-parse", "HEAD") == work
    assert "RESUMED" in out
    assert "1 commit(s) not on origin/main" in out
    assert "1 commit(s) behind" in out


def test_second_create_without_remove_is_refused(repo: Path) -> None:
    _ok(_run(repo))
    done = _run(repo)
    assert done.returncode != 0
    assert "already exists" in done.stdout + done.stderr


def test_remove_refuses_while_refinement_outputs_remain(repo: Path) -> None:
    (repo / ".gitignore").write_text("tsumugin_gpx/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "ignore")
    _git(repo, "push", "-q", "origin", "main")
    _ok(_run(repo))
    gpx = _worktree(repo) / "tsumugin_gpx" / "x.gpx"
    gpx.parent.mkdir()
    gpx.write_text("x", encoding="utf-8")

    done = _run(repo, "-Remove")

    assert done.returncode != 0
    assert "refinement outputs remain" in done.stdout + done.stderr
    assert gpx.exists()
