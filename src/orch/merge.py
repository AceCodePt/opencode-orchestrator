from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import dispatch, harness, server, state, verify

TASKS_REL = "tasks"


@dataclass
class MergeResult:
    ok: bool = True
    steps: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    conflicted: bool = False
    retry: bool = False

    def step(self, msg: str) -> None:
        self.steps.append(msg)

    def fail(self, msg: str) -> None:
        self.problems.append(msg)
        self.ok = False


def _git(cwd: Path, *args: str, timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def _git_stdout(cwd: Path, *args: str, timeout: int = 60) -> tuple[int, str]:
    """Like `_git`, but stderr is kept out of the value a caller parses."""
    try:
        p = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return p.returncode, (p.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def _hook_env(name: str, branch: str, worktree: Path | None,
              base: str) -> dict[str, str]:
    return {
        "TASK_NAME": name,
        "BRANCH_NAME": branch,
        "WORKTREE_PATH": str(worktree or ""),
        "WORKTREE_NAME": worktree.name if worktree else name,
        "BASE_BRANCH": base,
    }


def _branch_exists(cwd: Path, branch: str) -> bool:
    code, _ = _git(cwd, "rev-parse", "--verify", "--quiet",
                   f"refs/heads/{branch}")
    return code == 0


def _forget_claim(base_wt: Path, branch: str) -> None:
    """Drop the claim marker once the branch it describes is gone."""
    _git(base_wt, "update-ref", "-d", state.claim_ref(branch))


def _merged_into_head(cwd: Path, branch: str) -> bool:
    """True when <branch> is reachable from cwd's HEAD.

    `git branch -d` checks the branch's *upstream*, not HEAD, so a branch that
    was just fast-forwarded into base still refuses deletion when its own
    upstream is behind ("not fully merged"). Deletion after a merge must look
    at HEAD instead."""
    code, _ = _git(cwd, "merge-base", "--is-ancestor", branch, "HEAD")
    return code == 0


def _kill_dispatch(worktree: Path) -> None:
    pid = state.dispatch_pid(str(worktree))
    if pid is None:
        return
    ticks = server.proc_start_ticks(pid)
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.time() + 5
    while time.time() < deadline:
        if state.dispatch_pid(str(worktree)) is None:
            return
        time.sleep(0.2)
    # Only escalate if it really is still the same process; the pid may have
    # been recycled in the meantime.
    if ticks is None or server.pid_alive(pid, ticks):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _short(text: object, limit: int = 80) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _real_worktree(worktree: Path | None) -> Path | None:
    """Normalise the empty-path value callers use for "no worktree"."""
    if worktree is None:
        return None
    wt = Path(worktree)
    return None if str(wt) in ("", ".") else wt


def _stop_location_workers(worktree: Path) -> list[str]:
    """Terminate shell commands and PTYs the shared service is still running
    for this worktree. They outlive the turn that started them (a background
    shell makes the session idle), so removing the worktree underneath them
    leaves processes with a deleted cwd. Only the location's live workers are
    touched; the service and its sessions are left alone."""
    info = server.current()
    if info is None:
        return []
    location = str(worktree)
    steps: list[str] = []
    for sh in harness.shells(info.port, location):
        if str(sh.get("status") or "") != "running":
            continue
        sid = str(sh.get("id") or "")
        if not sid:
            continue
        harness.remove_shell(info.port, sid, location)
        steps.append(f"stopped background shell {sid}: "
                     f"{_short(sh.get('command'))}")
    for pty in harness.ptys(info.port, location):
        if str(pty.get("status") or "") != "running":
            continue
        pid = str(pty.get("id") or "")
        if not pid:
            continue
        harness.remove_pty(info.port, pid, location)
        steps.append(f"stopped PTY {pid}: "
                     f"{_short(pty.get('title') or pty.get('command'))}")
    return steps


def _archive(common: Path, base_wt: Path, name: str, base: str) -> list[str]:
    steps: list[str] = []
    src = Path(TASKS_REL) / name / "task.md"
    if not (base_wt / src).exists():
        steps.append(f"nothing to archive: {src} is not on {base}")
        return steps
    dest = Path(state.archive_dest(base_wt, base, name))
    (base_wt / dest).parent.mkdir(parents=True, exist_ok=True)
    code, out = _git(base_wt, "mv", str(src), str(dest))
    if code != 0:
        steps.append(f"archive mv failed: {out[:200]}")
        return steps
    code, out = _git(base_wt, "commit", "-q",
                     "-m", f"orch: archive {name}")
    if code != 0:
        steps.append(f"archive commit failed: {out[:200]}")
        return steps
    empty = base_wt / Path(TASKS_REL) / name
    try:
        empty.rmdir()
    except OSError:
        pass
    steps.append(f"archived {TASKS_REL}/{name} -> {dest}")
    return steps


def _remove_worktree_and_branch(
    common: Path, base_wt: Path, name: str, branch: str,
    worktree: Path | None,
    base: str, r: MergeResult, force_delete: bool = False,
) -> None:
    worktree = _real_worktree(worktree)
    env = _hook_env(name, branch, worktree, base)

    if worktree is not None and worktree.exists():
        _kill_dispatch(worktree)
        ok, msg = dispatch.run_hook(worktree, "pre-task-cleanup", env)
        r.step(msg)
        if not ok:
            r.fail("pre-task-cleanup blocked the cleanup; worktree survives")
            return

        for step in _stop_location_workers(worktree):
            r.step(step)

        code, out = _git(common, "worktree", "remove", str(worktree))
        if code != 0:
            code, out = _git(common, "worktree", "remove", "--force",
                             str(worktree))
        if code != 0:
            r.fail(f"could not remove worktree {worktree}: {out[:300]}")
            return
        r.step(f"removed worktree {worktree}")
    else:
        # The worktree vanished before cleanup ran (a manual removal, a crash,
        # or a previous cleanup that stopped half-way). There is nothing left
        # to tear down there; the branch and the spec still need closing.
        r.step(f"worktree {worktree or name} already gone")
        _git(common, "worktree", "prune")

    ok, msg = dispatch.run_hook(base_wt, "pre-branch-delete", env)
    r.step(msg)
    if not ok:
        r.fail(f"pre-branch-delete blocked; branch {branch} survives")
        return

    if not _branch_exists(base_wt, branch):
        r.step(f"branch {branch} already gone")
        _forget_claim(base_wt, branch)
        _git(common, "worktree", "prune")
        dispatch.run_hook(base_wt, "post-task-cleanup", env)
        return

    flag = "-D" if (force_delete or _merged_into_head(base_wt, branch)) else "-d"
    code, out = _git(base_wt, "branch", flag, branch)
    if code != 0:
        r.fail(f"could not delete branch {branch}: {out[:300]}")
        return
    r.step(f"deleted branch {branch}")

    _forget_claim(base_wt, branch)
    _git(common, "worktree", "prune")
    dispatch.run_hook(base_wt, "post-task-cleanup", env)


def _ahead_counts(cwd: Path, base: str, branch: str) -> tuple[int, int]:
    """(carried, own) non-merge commits on <branch> that <base> lacks.

    `carried` counts all of them; `own` drops the ones whose patch <base>
    already has. A rewritten base (a rebase of published history, a pull
    --rebase over a force-push) leaves the branch carrying a patch-identical
    copy of base's own commits: carried is large, own is the handful the task
    actually produced."""
    carried = own = 0
    code, out = _git_stdout(cwd, "rev-list", "--count", "--no-merges",
                            f"{base}..{branch}")
    if code == 0 and out.isdigit():
        carried = int(out)
    code, out = _git_stdout(cwd, "rev-list", "--count", "--cherry-pick",
                            "--right-only", "--no-merges", f"{base}...{branch}")
    if code == 0 and out.isdigit():
        own = int(out)
    return carried, own


def _fork_point(cwd: Path, base: str, branch: str) -> tuple[str | None, str | None]:
    """(fork, merge_base) for <branch> against <base>.

    The fork point prefers base's reflog, which still remembers the tip the
    branch was cut from after base was rewritten; the plain merge base is the
    fallback when the reflog is gone. The two differ exactly in the rewritten
    case, which is what callers report."""
    code, out = _git_stdout(cwd, "merge-base", base, branch)
    merge_base = out if code == 0 and out else None
    code, out = _git_stdout(cwd, "merge-base", "--fork-point", base, branch)
    fork = out if code == 0 and out else None
    return (fork or merge_base), merge_base


def _refuses_base_worktree(wt: Path, branch: str, r: MergeResult) -> bool:
    """Guard the destructive paths against a mis-resolved project base: a
    worktree whose own config names it as the base is never a task, so it must
    never be rebased, merged, reset or removed by the task machinery."""
    if branch and state.declared_base(wt) == branch:
        r.fail(f"{wt} is the base worktree for {branch}, not a task; refusing "
               f"to rebase, merge or tear it down. The project's base was "
               f"misread this cycle.")
        return True
    return False


def _catch_up_problem(cwd: Path, base: str, branch: str, why: str) -> str:
    carried, own = _ahead_counts(cwd, base, branch)
    duplicated = (
        f" It still carries {carried - own} commit(s) already in {base} "
        f"(the base history was rewritten); the rebase drops them."
        if carried > own else ""
    )
    return (f"{branch} {why}; catch it up (rebase) and verify the integrated "
            f"tree before merging.{duplicated}")


def rebase_onto(worktree: Path, base: str) -> MergeResult:
    """Rebase the task branch onto <base> inside its own worktree, so the base
    is never left mid-merge. A conflict is left in progress: the task's agent
    resolves it there, with the code it already knows, and the daemon verifies
    the integrated tree before merging it forward."""
    r = MergeResult()
    wt = Path(worktree)
    code, out = _git_stdout(wt, "symbolic-ref", "--short", "-q", "HEAD")
    branch = out if code == 0 and out else "HEAD"
    if _refuses_base_worktree(wt, branch, r):
        return r
    fork, merge_base = _fork_point(wt, base, branch)
    if fork and merge_base and fork != merge_base:
        _code, short = _git_stdout(wt, "rev-parse", "--short", fork)
        r.step(f"{branch} was cut from {short}; {base} no longer contains it "
               f"(the base history was rewritten), so the rebase re-anchors")
    carried, own = _ahead_counts(wt, base, branch)
    if carried > own:
        r.step(f"{branch} carries {carried - own} commit(s) already in {base}; "
               f"only its {own} own commit(s) are replayed")
    code, out = _git(wt, "rebase", "--fork-point",
                     "--no-reapply-cherry-picks", base)
    if code == 0:
        r.step(f"rebased onto {base}")
        return r
    if state._rebasing(wt):
        r.conflicted = True
        r.fail(
            "the rebase onto base conflicts. It is left in progress in the task "
            "worktree: resolve the files, `git add` them, then `git rebase "
            "--continue`. The base is untouched."
        )
        return r
    # Not a conflict: undo any partial state so the worktree stays usable.
    _git(wt, "rebase", "--abort")
    r.fail(f"rebase onto {base} failed: {out[-1500:]}")
    return r


def merge_and_cleanup(
    common: Path,
    name: str,
    branch: str,
    worktree: Path,
    base: str = "main",
) -> MergeResult:
    r = MergeResult()
    wt = Path(worktree)
    base_wt = state._base_worktree(common, base)
    if base_wt is None:
        r.fail(f"no worktree on {base} found in {common}; cannot merge without one")
        return r
    r.step(f"base worktree: {base_wt} on {base}")

    if _refuses_base_worktree(wt, branch, r):
        return r

    if state._base_merging(common, base):
        r.fail("the base worktree is mid-merge (a conflict awaits resolution); "
               "finish or abort that merge first")
        return r

    if state._dirty(base_wt):
        r.fail(f"the base worktree {base_wt} has uncommitted work; commit or "
               f"stash it before merging, so no human change is swept in")
        return r

    if not wt.exists():
        r.fail(f"worktree {wt} no longer exists")
        return r
    if state._dirty(wt):
        r.fail(f"worktree {wt} has uncommitted work; only a committed, diffing "
               f"branch is merged. The verification hook must have passed and committed.")
        return r

    if state._merged_into_base(common, base, branch) is True:
        # The branch's latest commit is already in base: a human merged it by
        # hand, or a conflict resolution finished outside this loop. Nothing is
        # left to merge, but the teardown and the cleanup hooks still apply.
        # Refuse an empty claim: its tip is an older base commit and it is
        # contained too, which must stay a human decision, not a silent archive.
        if not state._produced_since_claim(common, branch):
            r.fail(f"{branch} is already contained in {base} but committed "
                   f"nothing since its claim; there is nothing to merge. Review "
                   f"it, then close it with `orch task archive` or `orch task reset`.")
            return r
        r.step(f"{branch} is already contained in {base}; nothing to merge")
        _remove_worktree_and_branch(common, base_wt, name, branch, wt, base, r)
        if not r.ok:
            return r
        for s in _archive(common, base_wt, name, base):
            r.step(s)
        r.step(f"{name} -> already merged and archived")
        return r

    if state._behind(common, base, branch):
        # A fast-forward cannot land a branch that is missing base commits. The
        # daemon catches the branch up and re-verifies first; refuse rather than
        # create a merge commit that nobody verified.
        r.retry = True
        r.fail(_catch_up_problem(common, base, branch, f"is behind {base}"))
        return r

    code, out = _git(base_wt, "merge", "--ff-only", branch)
    if code != 0:
        _rc, head = _git(base_wt, "rev-parse", "-q", "--verify", "MERGE_HEAD")
        if _rc == 0 and head:
            _git(base_wt, "merge", "--abort")
        if state._behind(common, base, branch):
            r.retry = True
            r.fail(f"{base} advanced while {branch} was being checked; catch it "
                   f"up again and re-verify")
        else:
            r.fail(f"the merge into {base} is not a fast-forward: {out[-1500:]}. "
                   f"The branch {branch} was NOT merged and the worktree survives.")
        return r
    r.step(f"merged {branch} into {base}")

    _remove_worktree_and_branch(common, base_wt, name, branch, wt, base, r)
    if not r.ok:
        return r

    for s in _archive(common, base_wt, name, base):
        r.step(s)
    r.step(f"{name} -> merged and archived")
    return r


def reset_task(
    common: Path,
    name: str,
    branch: str,
    worktree: Path | None,
    base: str = "main",
) -> MergeResult:
    """Return a claimed task to `todo`: delete the worktree and branch, keep
    the spec in tasks/. A deliberate human action - the branch may hold work."""
    r = MergeResult()
    base_wt = state._base_worktree(common, base)
    if base_wt is None:
        r.fail(f"no worktree on {base} found in {common}; cannot reset without one")
        return r
    worktree = _real_worktree(worktree)
    if worktree is not None and worktree.exists():
        wt = worktree
        if _refuses_base_worktree(wt, branch, r):
            return r
        _kill_dispatch(wt)
        for step in _stop_location_workers(wt):
            r.step(step)
        code, out = _git(common, "worktree", "remove", "--force", str(wt))
        if code != 0:
            r.fail(f"could not remove worktree {wt}: {out[:300]}")
            return r
        r.step(f"removed worktree {wt}")
    else:
        r.step(f"worktree {worktree or name} already gone")
    if _branch_exists(base_wt, branch):
        code, out = _git(base_wt, "branch", "-D", branch)
        if code != 0:
            r.fail(f"could not delete branch {branch}: {out[:300]}")
            return r
        r.step(f"deleted branch {branch}")
    else:
        r.step(f"branch {branch} already gone")
    _forget_claim(base_wt, branch)
    _git(common, "worktree", "prune")
    return r


def remove_task(
    common: Path,
    name: str,
    branch: str,
    worktree: Path | None,
    base: str = "main",
) -> MergeResult:
    r = MergeResult()
    base_wt = state._base_worktree(common, base)
    if base_wt is None:
        r.fail(f"no worktree on {base} found in {common}; cannot clean up without one")
        return r
    r.step(f"base worktree: {base_wt} on {base}")

    wt = _real_worktree(worktree)
    if wt is not None and _refuses_base_worktree(wt, branch, r):
        return r

    if state._base_merging(common, base):
        r.fail("the base worktree is mid-merge (a conflict awaits resolution); "
               "finish or abort that merge first")
        return r

    _remove_worktree_and_branch(common, base_wt, name, branch, worktree, base, r,
                                force_delete=True)
    if not r.ok:
        return r

    for s in _archive(common, base_wt, name, base):
        r.step(s)
    r.step(f"{name} -> removed (nothing to merge) and archived")
    return r
