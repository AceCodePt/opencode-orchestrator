from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orch import merge, state  # noqa: E402


def _git(cwd, *args):
    p = subprocess.run(["git", "-C", str(cwd), *args],
                       capture_output=True, text=True, timeout=10)
    assert p.returncode == 0, f"git {args}: {p.stderr}"
    return p.stdout.strip()


def _bare_repo(tmp: tempfile.TemporaryDirectory) -> Path:
    seed = Path(tmp.name) / "seed"
    _git(Path(tmp.name), "init", "-b", "main", str(seed))
    _git(seed, "config", "user.email", "t@t")
    _git(seed, "config", "user.name", "t")
    (seed / "README").write_text("hello")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "initial")

    bare = Path(tmp.name) / "lab.git"
    _git(Path(tmp.name), "clone", "--bare", str(seed), str(bare))

    main_wt = Path(tmp.name) / "main"
    _git(bare, "worktree", "add", str(main_wt), "main")
    _git(main_wt, "config", "user.email", "t@t")
    _git(main_wt, "config", "user.name", "t")
    (main_wt / ".orchestration" / "hooks").mkdir(parents=True)
    (main_wt / ".orchestration" / "config.json").write_text(
        '{"baseBranch": "main"}\n')
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "orchestration setup")

    # declare the task on base so archive/scan can see it
    (main_wt / "tasks" / "task-a").mkdir(parents=True)
    (main_wt / "tasks" / "task-a" / "task.md").write_text("# Task A\n")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "declare task-a")
    return bare


def _claim_task(bare: Path, name: str, content: str = "# task-a") -> Path:
    wt = bare.parent / name
    _git(bare, "worktree", "add", "-b", name, str(wt), "main")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    (wt / "task.py").write_text(content)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", f"work for {name}")
    return wt


def _rewrite_tip(worktree: Path) -> str:
    """Recreate HEAD with a new SHA but the same tree, message and parent, the
    way a rebase or `pull --rebase` rewrites published history. The pinned
    committer date keeps the commit distinct even when the original was made in
    the same second. Leaves the worktree on the new commit and returns it."""
    tree = _git(worktree, "rev-parse", "HEAD^{tree}")
    parent = _git(worktree, "rev-parse", "HEAD^")
    message = _git(worktree, "log", "-1", "--format=%B")
    env = dict(os.environ,
               GIT_COMMITTER_DATE="2020-01-01T00:00:00 +0000",
               GIT_AUTHOR_DATE="2020-01-01T00:00:00 +0000")
    p = subprocess.run(["git", "-C", str(worktree), "commit-tree", tree,
                        "-p", parent, "-m", message],
                       capture_output=True, text=True, env=env, timeout=10)
    assert p.returncode == 0, p.stderr
    new = p.stdout.strip()
    _git(worktree, "reset", "--hard", new)
    return new


def test_merge_done_task_folds_branch_archives_and_cleans_up() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt = _claim_task(bare, "task-a")

    r = merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")
    assert r.ok, r.problems
    assert any("merged" in s for s in r.steps)
    assert any("archived" in s for s in r.steps)

    main_wt = bare.parent / "main"
    log = _git(main_wt, "log", "--oneline")
    assert "work for task-a" in log

    assert not wt.exists(), "worktree should be gone"
    assert "task-a" not in _git(bare, "branch", "--list")
    assert (main_wt / "archive" / "task-a" / "task.md").exists(), \
        "the spec must be archived"
    assert not (main_wt / "tasks" / "task-a").exists(), \
        "the spec must leave the active backlog"
    tmp.cleanup()
    print("ok: done task merged, archived, worktree + branch cleaned up")


def test_merge_archives_a_reused_slug_to_a_timestamped_spot() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt1 = _claim_task(bare, "task-a")
    r1 = merge.merge_and_cleanup(bare, "task-a", "task-a", wt1, "main")
    assert r1.ok, r1.problems

    # Reuse the slug: an old generation sits at archive/task-a/, a fresh
    # declared task-a is created, claimed, and merged again.
    main_wt = bare.parent / "main"
    (main_wt / "tasks" / "task-a").mkdir(parents=True)
    (main_wt / "tasks" / "task-a" / "task.md").write_text("# Task A gen 2\n")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "declare task-a again")

    wt2 = _claim_task(bare, "task-a", content="# task-a gen2")
    r2 = merge.merge_and_cleanup(bare, "task-a", "task-a", wt2, "main")
    assert r2.ok, r2.problems

    assert (main_wt / "archive" / "task-a" / "task.md").exists(), \
        "generation 1 must survive the reuse"
    gens = sorted(p for p in (main_wt / "archive" / "task-a").iterdir()
                  if p.is_dir() and p.name != "task.md")
    assert len(gens) == 1, gens
    assert (gens[0] / "task.md").exists(), \
        "generation 2 must land in a timestamped archive spot"
    tmp.cleanup()
    print("ok: the daemon merge path archives a reused slug without clobbering gen 1")


def test_merge_refuses_a_dirty_worktree() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt = _claim_task(bare, "task-a")
    (wt / "uncommitted.py").write_text("# dirty")

    r = merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")
    assert not r.ok
    assert any("uncommitted" in p for p in r.problems), r.problems
    assert wt.exists()
    tmp.cleanup()
    print("ok: a dirty worktree is never merged")


def test_merge_refuses_a_branch_behind_base_and_leaves_the_base_clean() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt = _claim_task(bare, "task-a")

    main_wt = bare.parent / "main"
    base_tip = _git(main_wt, "rev-parse", "HEAD")
    (main_wt / "task.py").write_text("# conflicting")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "conflicting change on main")
    newer = _git(main_wt, "rev-parse", "HEAD")

    r = merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")
    assert not r.ok
    assert r.retry, "a branch behind base must be caught up, not merged"
    assert not r.conflicted, "the base must not be left mid-merge"
    assert any("behind" in p for p in r.problems), r.problems
    assert wt.exists(), "worktree should survive"
    assert "task-a" in _git(main_wt, "branch", "--list"), "branch survives"
    assert _git(main_wt, "rev-parse", "HEAD") == newer, "base is untouched"
    assert not state._base_merging(bare, "main"), "no merge is left in progress"
    assert base_tip != newer
    tmp.cleanup()
    print("ok: a branch behind base is refused for catch-up, base left clean")


def test_rebase_catches_a_conflicting_branch_up_in_the_task_worktree() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt = _claim_task(bare, "task-a")

    main_wt = bare.parent / "main"
    (main_wt / "task.py").write_text("# conflicting")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "conflicting change on main")
    base_tip = _git(main_wt, "rev-parse", "HEAD")

    r = merge.rebase_onto(wt, "main")
    assert not r.ok and r.conflicted, r.problems
    assert state._rebasing(wt), "the rebase is left in progress for the agent"
    assert "<<<<<<<" in (wt / "task.py").read_text(), "conflict markers are present"
    assert _git(main_wt, "rev-parse", "HEAD") == base_tip, "base is untouched"
    assert not state._base_merging(bare, "main"), "the base is never mid-merge"

    # The task's agent resolves in its own worktree.
    (wt / "task.py").write_text("# resolved\n")
    _git(wt, "add", "-A")
    p = subprocess.run(["git", "-C", str(wt), "-c", "core.editor=true",
                        "rebase", "--continue"], capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert not state._rebasing(wt)
    assert not state._behind(bare, "main", "task-a"), "the branch is onto base"

    r2 = merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")
    assert r2.ok, r2.problems
    tmp.cleanup()
    print("ok: a conflict is resolved in the task worktree, then fast-forwarded")


def test_rebase_reanchors_a_branch_cut_from_a_rewritten_base() -> None:
    """A base branch rewritten under a task branch (a force-push, a
    `pull --rebase` of published history) leaves the branch carrying a
    patch-identical copy of base's own commits. Plain git merge sees 49
    conflicts against the rewritten base's own history; the catch-up rebase
    must drop that duplicated prefix and replay only the task's real work."""
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    main_wt = bare.parent / "main"
    (main_wt / "base.py").write_text("# base work\n")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "base work")
    wt = _claim_task(bare, "task-a")
    _git(bare, "merge-base", "--is-ancestor", "main", "task-a")

    new_tip = _rewrite_tip(main_wt)
    assert _git(bare, "rev-parse", "main") == new_tip
    assert _git(bare, "rev-list", "--count", "main..task-a") == "2", \
        "the branch still carries the old base tip"

    r = merge.rebase_onto(wt, "main")
    assert r.ok and not r.conflicted, r.problems
    assert _git(wt, "rev-list", "--count", "main..HEAD") == "1", \
        "only the task's own commit is replayed"
    assert _git(wt, "log", "--format=%s", "main..HEAD") == "work for task-a"
    assert any("rewritten" in s for s in r.steps), r.steps
    assert any("already in main" in s for s in r.steps), r.steps
    assert _git(main_wt, "rev-parse", "HEAD") == new_tip, "base is untouched"
    assert (wt / "task.py").exists(), "the task's work survives"
    assert (wt / "base.py").exists(), "the rewritten base's work is carried"
    tmp.cleanup()
    print("ok: a rewritten base re-anchors the branch to its own commits")


def test_merge_names_the_rewritten_base_instead_of_a_bare_behind() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    main_wt = bare.parent / "main"
    (main_wt / "base.py").write_text("# base work\n")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "base work")
    wt = _claim_task(bare, "task-a")
    _rewrite_tip(main_wt)

    r = merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")
    assert not r.ok and r.retry, r.problems
    assert any("rewritten" in p for p in r.problems), r.problems
    assert any("1 commit(s) already in main" in p for p in r.problems), r.problems
    assert wt.exists(), "the worktree survives for the catch-up"
    tmp.cleanup()
    print("ok: a rewritten base is named when a merge is handed back")


def test_task_paths_refuse_to_touch_the_base_worktree() -> None:
    """If the project's base is misread, the base branch must not be rebased,
    merged or torn down as if it were a task. Its own config names it as base."""
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    main_wt = bare.parent / "main"

    r = merge.rebase_onto(main_wt, "main")
    assert not r.ok
    assert any("base worktree" in p for p in r.problems), r.problems

    r2 = merge.merge_and_cleanup(bare, "main", "main", main_wt, "main")
    assert not r2.ok
    assert any("base worktree" in p for p in r2.problems), r2.problems

    r3 = merge.remove_task(bare, "main", "main", main_wt, "main")
    assert not r3.ok
    assert any("base worktree" in p for p in r3.problems), r3.problems

    assert main_wt.exists(), "the base worktree survives"
    assert "main" in _git(bare, "branch", "--list"), "the base branch survives"
    tmp.cleanup()
    print("ok: the destructive task paths refuse the base worktree")


def test_merge_refuses_while_the_base_is_mid_merge() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt = _claim_task(bare, "task-a")
    wt2 = _claim_task(bare, "task-b")

    main_wt = bare.parent / "main"
    (main_wt / "task.py").write_text("# conflicting")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "conflicting change on main")

    # A mid-merge base (a human or a legacy resolver left it) blocks merging.
    p = subprocess.run(["git", "-C", str(main_wt), "merge", "--no-edit",
                        "--no-ff", "task-a"], capture_output=True, text=True)
    assert p.returncode != 0, "the merge must conflict"
    assert state._base_merging(bare, "main"), "the base is mid-merge"

    r2 = merge.merge_and_cleanup(bare, "task-b", "task-b", wt2, "main")
    assert not r2.ok and any("mid-merge" in p for p in r2.problems), r2.problems
    assert wt2.exists(), "the second task must not be torn down either"
    tmp.cleanup()
    print("ok: the daemon cannot merge a second task over a mid-merge base")


def test_remove_task_handles_the_noop_case() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    # claim but produce nothing (branch == base)
    wt = bare.parent / "noop-task"
    _git(bare, "worktree", "add", "-b", "noop-task", str(wt), "main")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    _git(wt, "commit", "-q", "--allow-empty", "-m", "nothing")

    main_wt = bare.parent / "main"
    (main_wt / "tasks" / "noop-task").mkdir(parents=True)
    (main_wt / "tasks" / "noop-task" / "task.md").write_text("# Noop\n")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "declare noop-task")

    r = merge.remove_task(bare, "noop-task", "noop-task", wt, "main")
    assert r.ok, r.problems
    assert not wt.exists()
    assert "noop-task" not in _git(main_wt, "branch", "--list")
    assert (main_wt / "archive" / "noop-task" / "task.md").exists()
    tmp.cleanup()
    print("ok: a no-op task is removed and archived")


def test_reset_task_returns_to_todo_without_archiving() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt = _claim_task(bare, "task-a")

    main_wt = bare.parent / "main"
    r = merge.reset_task(bare, "task-a", "task-a", wt, "main")
    assert r.ok, r.problems
    assert not wt.exists()
    assert "task-a" not in _git(main_wt, "branch", "--list")
    assert (main_wt / "tasks" / "task-a" / "task.md").exists(), \
        "reset keeps the spec in the backlog"
    assert not (main_wt / "archive" / "task-a").exists()
    tmp.cleanup()
    print("ok: reset deletes the branch and worktree, keeps the spec")


def test_pre_task_cleanup_hook_blocks() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)

    main_wt = bare.parent / "main"
    hook = main_wt / ".orchestration" / "hooks" / "pre-task-cleanup"
    hook.write_text("#!/usr/bin/env bash\nexit 1\n")
    hook.chmod(0o755)
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "add blocking hook")

    wt = _claim_task(bare, "task-a")
    r = merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")
    assert not r.ok
    assert any("blocked" in p for p in r.problems)
    assert wt.exists(), "worktree should survive a blocked cleanup"

    assert "work for task-a" in _git(main_wt, "log", "--oneline"), \
        "merge should have landed before the hook"
    tmp.cleanup()
    print("ok: pre-task-cleanup hook blocks worktree removal, merge survives")


def test_scan_after_merge_sees_nothing_claimed() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt = _claim_task(bare, "task-a")
    merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")

    main_wt = bare.parent / "main"
    proj = state.Project.from_dir(main_wt)
    assert proj is not None
    tasks = {t.name: t for t in proj.scan()}
    assert "task-a" in tasks and tasks["task-a"].archived
    assert tasks["task-a"].status == state.ARCHIVED
    tmp.cleanup()
    print("ok: after merge the task reads as archived")


def test_cli_merge_fires_the_merged_global_hook() -> None:
    import argparse
    from orch import cli

    saved = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    tmp = tempfile.TemporaryDirectory()
    try:
        os.environ["XDG_CONFIG_HOME"] = tmp.name
        os.environ["XDG_STATE_HOME"] = str(Path(tmp.name) / "state")
        marker = Path(tmp.name) / "marker"
        hooks_dir = Path(tmp.name) / "orch" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "merged").write_text(
            "#!/usr/bin/env bash\n"
            f"echo \"$ORCH_EVENT:$ORCH_ACTION:$PROJECT_NAME:$TASK_NAME\" > {marker}\n")
        (hooks_dir / "merged").chmod(0o755)

        bare = _bare_repo(tmp)
        _claim_task(bare, "task-a")
        main_wt = bare.parent / "main"

        rc = cli.cmd_task_merge(argparse.Namespace(directory=str(main_wt),
                                                   name="task-a"))
        assert rc == 0, rc
        deadline = time.time() + 5
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "the CLI merge must fire the merged global hook"
        assert marker.read_text().strip() == "merged:cli:lab:task-a"
    finally:
        tmp.cleanup()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("ok: `orch task merge` fires the merged global hook with the env contract")


def test_merge_without_name_from_task_worktree() -> None:
    import argparse
    from orch import cli

    saved = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    tmp = tempfile.TemporaryDirectory()
    try:
        os.environ["XDG_CONFIG_HOME"] = tmp.name
        os.environ["XDG_STATE_HOME"] = str(Path(tmp.name) / "state")
        bare = _bare_repo(tmp)
        wt = _claim_task(bare, "task-a")
        main_wt = bare.parent / "main"

        rc = cli.cmd_task_merge(argparse.Namespace(directory=str(wt), name=None))
        assert rc == 0, rc

        assert "work for task-a" in _git(main_wt, "log", "--oneline")
        assert not wt.exists(), "worktree should be gone"
        assert (main_wt / "archive" / "task-a" / "task.md").exists(), \
            "the spec must be archived"
    finally:
        tmp.cleanup()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("ok: `orch task merge` from a task worktree with no name merges that task")


def test_merge_without_name_from_base_refuses() -> None:
    import argparse
    from orch import cli

    tmp = tempfile.TemporaryDirectory()
    try:
        bare = _bare_repo(tmp)
        _claim_task(bare, "task-a")
        main_wt = bare.parent / "main"

        rc = cli.cmd_task_merge(argparse.Namespace(directory=str(main_wt), name=None))
        assert rc == 2, rc
    finally:
        tmp.cleanup()
    print("ok: `orch task merge` from the base worktree with no name refuses")


def test_teardown_stops_running_shells_and_ptys() -> None:
    import types
    from orch import harness, server

    saved_current = server.current
    saved = {name: getattr(harness, name)
             for name in ("shells", "ptys", "remove_shell", "remove_pty")}
    calls: list[tuple[str, str, str]] = []
    try:
        server.current = lambda: types.SimpleNamespace(port=4096)
        harness.shells = lambda port, d: [
            {"id": "sh_live", "status": "running", "cwd": d,
             "command": "npm run ingest"},
            {"id": "sh_done", "status": "exited", "cwd": d,
             "command": "true"},
        ]
        harness.ptys = lambda port, d: [
            {"id": "pty_live", "status": "running", "cwd": d, "title": "dev"},
            {"id": "pty_done", "status": "exited", "cwd": d, "title": "old"},
        ]
        harness.remove_shell = (
            lambda port, sid, d: calls.append(("shell", sid, d)))
        harness.remove_pty = (
            lambda port, pid, d: calls.append(("pty", pid, d)))

        steps = merge._stop_location_workers(Path("/wt"))
        assert calls == [
            ("shell", "sh_live", "/wt"),
            ("pty", "pty_live", "/wt"),
        ], calls
        assert any("stopped background shell sh_live" in s for s in steps), steps
        assert any("stopped PTY pty_live" in s for s in steps), steps
    finally:
        server.current = saved_current
        for name, fn in saved.items():
            setattr(harness, name, fn)
    print("ok: teardown stops only the location's live shells and PTYs")


def test_merge_deletes_a_merged_branch_that_is_ahead_of_its_upstream() -> None:
    """A task branch often has an unpushed tip. `git branch -d` checks the
    branch's upstream, not HEAD, so a branch that was just fast-forwarded into
    base still refuses deletion. The merge already landed: cleanup must delete
    it with -D and archive the spec instead of leaving a phantom claimed task."""
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    wt = _claim_task(bare, "task-a")
    main_wt = bare.parent / "main"

    # The bare repo has `origin` = the seed checkout, but a bare clone carries
    # no fetch refspec. Add one so the pushed branch gets a tracking ref, then
    # add a commit the upstream never sees.
    _git(bare, "config", "remote.origin.fetch",
         "+refs/heads/*:refs/remotes/origin/*")
    _git(bare, "push", "-q", "-u", "origin", "task-a")
    _git(bare, "fetch", "-q", "origin")

    # One local commit the upstream never saw.
    (wt / "second.py").write_text("# second")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "unpushed work")
    assert _git(bare, "rev-parse", "task-a") != \
        _git(bare, "rev-parse", "origin/task-a"), \
        "the upstream must be behind the branch tip"

    r = merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")
    assert r.ok, r.problems
    assert "task-a" not in _git(main_wt, "branch", "--list")
    assert (main_wt / "archive" / "task-a" / "task.md").exists(), \
        "the spec must be archived even though the upstream was behind"
    assert "unpushed work" in _git(main_wt, "log", "--oneline")
    tmp.cleanup()
    print("ok: a merged branch ahead of its upstream is deleted and archived")


def test_archive_closes_a_task_whose_worktree_is_already_gone() -> None:
    import argparse
    from orch import cli

    saved = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    tmp = tempfile.TemporaryDirectory()
    try:
        os.environ["XDG_CONFIG_HOME"] = tmp.name
        os.environ["XDG_STATE_HOME"] = str(Path(tmp.name) / "state")
        bare = _bare_repo(tmp)
        wt = _claim_task(bare, "task-a")
        main_wt = bare.parent / "main"
        _git(bare, "worktree", "remove", "--force", str(wt))
        _git(bare, "worktree", "prune")

        rc = cli.cmd_task_archive(
            argparse.Namespace(directory=str(main_wt), name="task-a"))
        assert rc == 0, rc
        assert _git(bare, "branch", "--list", "task-a").strip() == ""
        assert (main_wt / "archive" / "task-a" / "task.md").exists()
        assert not (main_wt / "tasks" / "task-a").exists()
    finally:
        tmp.cleanup()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("ok: `orch task archive` closes a task whose worktree vanished")


def test_reset_closes_a_task_whose_worktree_is_already_gone() -> None:
    import argparse
    from orch import cli

    saved = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    tmp = tempfile.TemporaryDirectory()
    try:
        os.environ["XDG_CONFIG_HOME"] = tmp.name
        os.environ["XDG_STATE_HOME"] = str(Path(tmp.name) / "state")
        bare = _bare_repo(tmp)
        wt = _claim_task(bare, "task-a")
        main_wt = bare.parent / "main"
        _git(bare, "worktree", "remove", "--force", str(wt))
        _git(bare, "worktree", "prune")

        rc = cli.cmd_task_reset(
            argparse.Namespace(directory=str(main_wt), name="task-a",
                               force=False))
        assert rc == 0, rc
        assert _git(bare, "branch", "--list", "task-a").strip() == ""
        assert (main_wt / "tasks" / "task-a" / "task.md").exists(), \
            "reset keeps the spec in the backlog"
        assert not (main_wt / "archive" / "task-a").exists()
    finally:
        tmp.cleanup()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("ok: `orch task reset` closes a task whose worktree vanished")


def test_merge_finalizes_a_branch_that_landed_outside_the_daemon() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    main_wt = bare.parent / "main"
    marker = Path(tmp.name) / "cleanup-ran"
    hook = main_wt / ".orchestration" / "hooks" / "pre-task-cleanup"
    hook.write_text("#!/usr/bin/env bash\n"
                    f"echo ran > {marker}\n")
    hook.chmod(0o755)
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "add cleanup hook")

    # Record the claim start the way dispatch does, then land the work by hand.
    base_tip = _git(main_wt, "rev-parse", "HEAD")
    wt = _claim_task(bare, "task-a")
    _git(bare, "update-ref", state.claim_ref("task-a"), base_tip)
    _git(main_wt, "merge", "--no-ff", "--no-edit", "task-a")
    merged_tip = _git(main_wt, "rev-parse", "HEAD")

    r = merge.merge_and_cleanup(bare, "task-a", "task-a", wt, "main")
    assert r.ok, r.problems
    assert any("already contained" in s for s in r.steps), r.steps
    assert marker.exists(), "the cleanup hooks must still run"
    assert not wt.exists(), "the worktree must be removed"
    assert "task-a" not in _git(main_wt, "branch", "--list")
    assert (main_wt / "archive" / "task-a" / "task.md").exists(), \
        "the spec must be archived"
    assert _git(main_wt, "rev-parse", "HEAD^") == merged_tip, \
        "only the archive commit is added; the work is not merged twice"
    verify_ref = subprocess.run(
        ["git", "-C", str(bare), "show-ref", "--verify", "-q",
         state.claim_ref("task-a")], capture_output=True, text=True)
    assert verify_ref.returncode != 0, "the claim marker is cleaned up"
    tmp.cleanup()
    print("ok: a branch already merged by hand is finalized, not merged twice")


def test_merge_refuses_to_finalize_an_empty_claim_that_is_contained() -> None:
    tmp = tempfile.TemporaryDirectory()
    bare = _bare_repo(tmp)
    main_wt = bare.parent / "main"

    wt = bare.parent / "noop-task"
    _git(bare, "worktree", "add", "-b", "noop-task", str(wt), "main")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    _git(bare, "update-ref", state.claim_ref("noop-task"),
         _git(bare, "rev-parse", "noop-task"))

    (main_wt / "tasks" / "noop-task").mkdir(parents=True)
    (main_wt / "tasks" / "noop-task" / "task.md").write_text("# Noop\n")
    _git(main_wt, "add", "-A")
    _git(main_wt, "commit", "-q", "-m", "declare noop and move base")
    assert state._merged_into_base(bare, "main", "noop-task") is True, \
        "the empty branch is an ancestor of base"

    r = merge.merge_and_cleanup(bare, "noop-task", "noop-task", wt, "main")
    assert not r.ok
    assert any("committed nothing" in p for p in r.problems), r.problems
    assert wt.exists(), "an empty claim is held for a human, never torn down"
    assert "noop-task" in _git(main_wt, "branch", "--list")
    tmp.cleanup()
    print("ok: an empty claim contained in base is refused, not finalized")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"\n{len(tests)} merge tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
