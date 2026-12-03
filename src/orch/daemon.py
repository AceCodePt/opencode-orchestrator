from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import agent, cron, dispatch, hooks, harness, merge, observe, server, sse, state, verify
from .harness import prompt_async

SETTLE_BUDGET_S = 30
STALL_BUDGET_S = 10 * 60
RETRIGGER_GRACE_S = 30
REVIEW_BACKOFF_S = 15 * 60
MERGE_BACKOFF_S = 30 * 60
VERIFY_TIMEOUT_S = 20 * 60
DISPATCH_BACKOFF_S = 60
MAX_ORCHESTRATED_S = 6 * 3600

RESTART_SERVER = "restart-server"
NEEDS_REVIEW = "needs-review"
MERGE = "merge"
REMOVE = "remove"
VERIFY = "verify"
DISPATCH = "dispatch"
RESOLVE = "resolve"
ALERT = "alert"
NOTE = "note"
CLEAR_ORPHANED = "clear-orphaned"
CRON = "cron"

LOG_NAME = "daemon.log"
CRON_STATE_NAME = "cron.json"

# The persistent log is a convenience mirror of journald, which already rotates.
# A bug that logs per tick must not be able to fill the disk, so the file is
# capped: once it passes MAX_LOG_BYTES it is truncated and only the tail kept.
MAX_LOG_BYTES = 16 * 1024 * 1024
KEEP_LOG_BYTES = 8 * 1024 * 1024


def _emit(line: str) -> None:
    """Print a daemon log line to stdout (journal) and append it to the
    persistent daemon log, so the daemon's decisions survive the journal."""
    ts = time.strftime("%H:%M:%S")
    print(f"{ts} {line}", flush=True)
    try:
        p = server.state_dir() / LOG_NAME
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(f"{ts} {line}\n")
        if p.stat().st_size > MAX_LOG_BYTES:
            _trim_log(p)
    except OSError:
        pass


def _trim_log(p: "Path") -> None:
    """Keep only the tail of an oversized daemon log."""
    try:
        with open(p, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - KEEP_LOG_BYTES))
            tail = fh.read()
        with open(p, "wb") as fh:
            fh.write(b"--- log trimmed (kept the most recent "
                     b"entries) ---\n" + tail)
    except OSError:
        pass


@dataclass
class Action:
    kind: str
    task: str | None = None
    reason: str = ""
    detail: str = ""
    project: str | None = None
    worktree: str | None = None
    branch: str | None = None
    base: str | None = None
    retry_cap: int = 3
    port: int | None = None
    session_ids: list[str] = field(default_factory=list)
    blocked: list[observe.Blocked] = field(default_factory=list)
    start: str | None = None
    wait_human_merge: bool = False
    orphaned: list[dict] = field(default_factory=list)
    cron: cron.CronJob | None = None
    slot: int | None = None


@dataclass
class LoopState:
    retries: dict[tuple[str, str], int] = field(default_factory=dict)
    fingerprint: dict[tuple[str, str], str] = field(default_factory=dict)
    last_fail: dict[tuple[str, str], int] = field(default_factory=dict)
    injected_at: dict[tuple[str, str], int] = field(default_factory=dict)
    settled_at: dict[tuple[str, str], int] = field(default_factory=dict)
    wait_until: dict[tuple[str, str], int] = field(default_factory=dict)
    verifying_until: dict[tuple[str, str], int] = field(default_factory=dict)
    alerted: set[str] = field(default_factory=set)
    cleared: set[str] = field(default_factory=set)
    trusted_alerted: set[str] = field(default_factory=set)
    dispatch_backoff: dict[tuple[str, str], int] = field(default_factory=dict)
    dispatch_error: dict[tuple[str, str], str] = field(default_factory=dict)
    dispatch_seen: dict[tuple[str, str], int] = field(default_factory=dict)
    dispatch_escaped: set[tuple[str, str]] = field(default_factory=set)
    resolve_retries: dict[tuple[str, str], int] = field(default_factory=dict)
    resolve_at: dict[tuple[str, str], int] = field(default_factory=dict)
    catchup_prompted: dict[tuple[str, str], int] = field(default_factory=dict)
    catchup_progress: dict[tuple[str, str], tuple[str, ...] | None] = \
        field(default_factory=dict)
    catchup_retries: dict[tuple[str, str], int] = field(default_factory=dict)
    merge_held_notified: set[tuple[str, str]] = field(default_factory=set)
    cron_last: dict[tuple[str, str], int] = field(default_factory=dict)
    cron_slot: dict[tuple[str, str], int] = field(default_factory=dict)
    cron_warned: set[str] = field(default_factory=set)


@dataclass
class Snapshot:

    now: int
    server_running: bool
    server_unresponsive: bool
    port: int | None
    tasks: list[state.TaskState]
    mem: LoopState
    policies: dict[str, state.SchedulerPolicy] = field(default_factory=dict)
    trusted: set[str] = field(default_factory=set)
    global_max: int | None = None
    settle_budget: int = SETTLE_BUDGET_S
    crons: list[cron.CronJob] = field(default_factory=list)
    cron_errors: list[str] = field(default_factory=list)


def project_label(project: str) -> str:
    p = Path(project)
    name = p.parent.name if p.name == ".git" else p.name
    return name[:-4] if name.endswith(".git") else name


def _commit_dirty(worktree: Path, message: str) -> None:
    """Commit whatever the agent left uncommitted, with the orch identity.
    Used only when there is no verification hook to do the commit."""
    if not state._dirty(worktree):
        return
    subprocess.run(["git", "-C", str(worktree), "add", "-A"],
                   capture_output=True, text=True)
    subprocess.run(
        ["git", "-C", str(worktree), "-c", "user.name=orch",
         "-c", "user.email=orch@localhost", "commit", "-q", "-m", message],
        capture_output=True, text=True,
    )


def _hook_env(a: Action, extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {"ORCH_ACTION": a.kind}
    if a.project:
        env["PROJECT_DIR"] = a.project
        env["PROJECT_NAME"] = project_label(a.project)
    if a.task:
        env["TASK_NAME"] = a.task
    if a.branch:
        env["BRANCH_NAME"] = a.branch
    if a.worktree:
        env["WORKTREE_PATH"] = a.worktree
        env["WORKTREE_NAME"] = Path(a.worktree).name
    if a.base:
        env["BASE_BRANCH"] = a.base
    if a.reason:
        env["ORCH_REASON"] = a.reason
    if a.detail:
        env["ORCH_DETAIL"] = a.detail
    if extra:
        env.update(extra)
    return env


def _hook_cwd(a: Action) -> Path | None:
    if a.worktree and os.path.isdir(a.worktree):
        return Path(a.worktree)
    if a.project and a.base:
        bwt = state._base_worktree(Path(a.project), a.base)
        if bwt is not None:
            return bwt
    return None


def _reset_loop(mem: LoopState, key: tuple[str, str],
                keep: tuple[str, ...] = ()) -> None:
    for name in ("settled_at", "fingerprint", "last_fail", "injected_at",
                 "verifying_until"):
        if name not in keep:
            getattr(mem, name).pop(key, None)


def decide(snap: Snapshot) -> list[Action]:
    actions: list[Action] = []
    mem = snap.mem

    if not snap.server_running or snap.server_unresponsive:
        why = ("is not running" if not snap.server_running
               else "is alive but answers nothing")
        actions.append(Action(
            RESTART_SERVER, None,
            f"the shared opencode service {why}",
            "every dispatched task lives inside this one process, so its death "
            "takes them all with it",
        ))
        return actions

    untrusted = sorted({t.project for t in snap.tasks
                        if t.project not in snap.trusted})
    for proj in untrusted:
        if proj in mem.trusted_alerted:
            continue
        mem.trusted_alerted.add(proj)
        actions.append(Action(
            ALERT, None, "project-not-trusted",
            f"supervised but not trusted; run `orch project trust` from any "
            f"worktree of this project to let the daemon verify, merge and "
            f"dispatch here", project=proj,
        ))

    for t in snap.tasks:
        if not t.claimed:
            continue
        if t.project not in snap.trusted:
            continue
        key = (t.project, t.name)

        if t.orphaned:
            fresh = [a for a in t.orphaned
                     if str(a.get("id") or a.get("requestID") or "") not in mem.cleared]
            if fresh:
                actions.append(Action(
                    CLEAR_ORPHANED, t.name,
                    "orphaned ask(s) from an aborted turn",
                    project=t.project, worktree=t.worktree, branch=t.branch,
                    base=t.base, port=snap.port, orphaned=fresh,
                ))

        if t.interrupted:
            if t.dirty or t.diff:
                if snap.now >= mem.wait_until.get(key, 0):
                    actions.append(Action(
                        NEEDS_REVIEW, t.name, "interrupted",
                        "the task's turn was aborted (a user stop, or the turn "
                        "died); its work is held for you to verify",
                        project=t.project, worktree=t.worktree, branch=t.branch,
                        base=t.base,
                    ))
                    mem.wait_until[key] = snap.now + REVIEW_BACKOFF_S
                _reset_loop(mem, key, keep=("wait_until",))
                continue
            # no work produced: fall through to the normal no-op close

        if t.session == state.SESSION_BLOCKED:
            for b in t.blocked:
                if b.request_id in mem.alerted:
                    continue
                actions.append(Action(
                    ALERT, t.name, f"blocked on {b.kind}",
                    f"{b.detail} [{b.request_id}]", project=t.project,
                    blocked=[b],
                ))
            actions.append(Action(NOTE, t.name, "blocked but alive",
                                  project=t.project))
            _reset_loop(mem, key)
            continue

        if t.session == state.SESSION_BUSY:
            _reset_loop(mem, key)
            continue

        if t.dispatch_orchestrated:
            mem.dispatch_seen.setdefault(key, snap.now)
            if (key not in mem.dispatch_escaped
                    and snap.now - mem.dispatch_seen[key] < MAX_ORCHESTRATED_S):
                _reset_loop(mem, key)
                continue
            mem.dispatch_escaped.add(key)
            mem.dispatch_seen.pop(key, None)
        else:
            mem.dispatch_seen.pop(key, None)
            mem.dispatch_escaped.discard(key)

        if not t.worktree or not os.path.isdir(t.worktree):
            # A vanished worktree cannot repair itself, so re-emitting every tick
            # would flood the log (hundreds of thousands of lines a day). Honour
            # the review backoff and re-surface only when it expires.
            if snap.now >= mem.wait_until.get(key, 0):
                actions.append(Action(
                    NEEDS_REVIEW, t.name, "worktree-gone",
                    "the worktree recorded for this branch does not exist",
                    project=t.project, worktree=t.worktree,
                    branch=t.branch, base=t.base,
                ))
                mem.wait_until[key] = snap.now + REVIEW_BACKOFF_S
            _reset_loop(mem, key, keep=("wait_until",))
            continue

        if t.conflicted:
            if t.wait_human_start:
                actions.append(Action(
                    NEEDS_REVIEW, t.name, "merge-conflict",
                    "the merge into base conflicts and is left in progress; resolve it "
                    "in the base worktree (fix the files, git add, git commit). The "
                    "branch is kept so the work is not lost.",
                    project=t.project, worktree=t.worktree,
                    branch=t.branch, base=t.base,
                ))
                mem.wait_until[key] = snap.now + REVIEW_BACKOFF_S
                _reset_loop(mem, key, keep=("wait_until",))
                continue

            base_wt = state._base_worktree(Path(t.project), t.base)
            if state.resolution_alive(snap.port, str(base_wt) if base_wt else None,
                                      t.name):
                _reset_loop(mem, key)
                continue
            if snap.now - mem.resolve_at.get(key, 0) < DISPATCH_BACKOFF_S:
                _reset_loop(mem, key)
                continue
            if state._base_merging(Path(t.project), t.base):
                retries = mem.resolve_retries.get(key, 0)
                if retries >= t.retry_cap:
                    actions.append(Action(
                        NEEDS_REVIEW, t.name, "merge-conflict",
                        f"auto-resolution failed after {retries} attempt(s); resolve it "
                        "in the base worktree (fix the files, git add, git commit)",
                        project=t.project, worktree=t.worktree,
                        branch=t.branch, base=t.base,
                    ))
                    mem.wait_until[key] = snap.now + REVIEW_BACKOFF_S
                    _reset_loop(mem, key, keep=("wait_until",))
                    continue
                actions.append(Action(
                    RESOLVE, t.name,
                    "merge-conflict: dispatching the AI to resolve it in base",
                    project=t.project, base=t.base,
                    start=str(base_wt) if base_wt else None,
                    retry_cap=t.retry_cap,
                ))
                mem.resolve_at[key] = snap.now
                mem.resolve_retries[key] = retries + 1
                _reset_loop(mem, key)
                continue

            mem.resolve_retries.pop(key, None)
            mem.resolve_at.pop(key, None)
            _reset_loop(mem, key)
            continue

        if t.status == state.MERGE_READY or (not t.dirty and not t.diff):
            if state._base_merging(Path(t.project), t.base):
                if key not in mem.merge_held_notified:
                    mem.merge_held_notified.add(key)
                    actions.append(Action(
                        NOTE, t.name, "held: base branch is mid-merge",
                        "another task's merge into base is unresolved; this "
                        "branch was built from the pre-conflict base, so it is "
                        "held until the base is healthy",
                        project=t.project, worktree=t.worktree,
                        branch=t.branch, base=t.base,
                    ))
                _reset_loop(mem, key)
                continue
            mem.merge_held_notified.discard(key)

        if snap.now < mem.wait_until.get(key, 0):
            # A backoff (e.g. from a failed merge or a held review) must hold the
            # task until it expires. A clean branch identical to base is no longer
            # swept automatically, so it must honour the backoff like every other
            # held case instead of having it spent on each tick.
            continue

        if key not in mem.settled_at:
            mem.settled_at[key] = snap.now
            continue
        if snap.now - mem.settled_at[key] < snap.settle_budget:
            continue

        if not t.dirty and not t.diff:
            if t.landed:
                # The branch's own commits are already in base: a human merged
                # it by hand, or a conflict resolution finished outside this
                # loop. There is nothing to merge, but the teardown the daemon
                # would have run still applies - cleanup hooks, worktree and
                # branch removal, archive. Reuse MERGE: merge_and_cleanup sees
                # the containment and only finalizes.
                actions.append(Action(
                    MERGE, t.name,
                    "branch is already contained in base",
                    "the merge landed outside the daemon; run the cleanup hooks, "
                    "remove the worktree and branch, and archive the spec",
                    project=t.project, worktree=t.worktree,
                    branch=t.branch, base=t.base,
                ))
                mem.wait_until[key] = snap.now + MERGE_BACKOFF_S
                _reset_loop(mem, key, keep=("wait_until",))
                continue
            # The branch tip is still base's tip: the agent stopped without
            # committing anything. That is "not busy", not "done" - a provider
            # error, a quota stop, or a crash leaves exactly this shape, and a
            # legitimate empty run is indistinguishable from a dead one. Hold it
            # for a human rather than removing the worktree, deleting the branch
            # and archiving the spec, which would destroy the evidence.
            if snap.now >= mem.wait_until.get(key, 0):
                actions.append(Action(
                    NEEDS_REVIEW, t.name,
                    "held: branch committed nothing since its claim",
                    "the branch tip is still base's tip; nothing was produced, so "
                    "there is nothing to merge or verify. The worktree and branch "
                    "are kept for you to review.",
                    project=t.project, worktree=t.worktree,
                    branch=t.branch, base=t.base,
                ))
                mem.wait_until[key] = snap.now + REVIEW_BACKOFF_S
                _reset_loop(mem, key, keep=("wait_until",))
                # The work has already settled; a held no-op must re-surface the
                # moment the review backoff expires, not after another settle
                # budget, so keep the settle timer spent.
                mem.settled_at[key] = snap.now
            continue

        if t.wait_human_merge and not t.dirty and t.diff:
            # clean, committed, waiting for the human's `orch task merge`
            continue

        fp = state.fingerprint(t.worktree)
        if mem.fingerprint.get(key) == fp:
            last = mem.last_fail.get(key, 0)
            if snap.now - last > STALL_BUDGET_S:
                actions.append(Action(
                    NEEDS_REVIEW, t.name,
                    f"stalled: unchanged for {snap.now - last}s after a verification failure",
                    "the agent was told what to fix and nothing changed",
                    project=t.project, worktree=t.worktree,
                    branch=t.branch, base=t.base,
                ))
                mem.wait_until[key] = snap.now + REVIEW_BACKOFF_S
                _reset_loop(mem, key, keep=("wait_until",))
            continue

        if snap.now < mem.verifying_until.get(key, 0):
            continue

        actions.append(Action(
            VERIFY, t.name, "settled: run the committed verification hook",
            project=t.project, worktree=t.worktree, branch=t.branch,
            base=t.base, retry_cap=t.retry_cap, port=snap.port,
            session_ids=t.session_ids,
            wait_human_merge=t.wait_human_merge,
        ))
        mem.verifying_until[key] = snap.now + VERIFY_TIMEOUT_S
        mem.settled_at.pop(key, None)

    _schedule(snap, actions)
    _cron(snap, actions)
    return actions


def _schedule(snap: Snapshot, actions: list[Action]) -> None:
    mem = snap.mem
    by_project: dict[str, list[state.TaskState]] = {}
    for t in snap.tasks:
        by_project.setdefault(t.project, []).append(t)

    global_in_flight = sum(
        1 for t in snap.tasks if t.claimed and not t.archived
    )
    for project, tasks in by_project.items():
        if project not in snap.trusted:
            continue
        pol = snap.policies.get(project)
        if not pol or not pol.enabled or not pol.start:
            continue
        if pol.max_concurrent <= 0:
            continue
        in_flight = sum(1 for t in tasks if t.claimed and not t.archived)
        for t in tasks:
            if in_flight >= pol.max_concurrent:
                break
            if snap.global_max is not None and \
                    global_in_flight >= snap.global_max:
                return
            if t.claimed or not t.declared or t.archived or t.wait_human_start:
                continue
            key = (project, t.name)
            if snap.now < mem.dispatch_backoff.get(key, 0):
                continue
            if not _deps_satisfied(tasks, t):
                continue
            actions.append(Action(
                DISPATCH, t.name, "todo: declared on base, no claim",
                detail="auto-dispatched by the scheduler",
                project=project, base=t.base,
                start=str(pol.start),
            ))
            in_flight += 1
            global_in_flight += 1


def _cron(snap: Snapshot, actions: list[Action]) -> None:
    """Turn each due cron schedule into a session-create action.

    `cron_last` is when the daemon last *checked* the job, so an occurrence
    that fell between two ticks - a restart, a slow verification pass - is
    still seen. A freshly declared job starts with a one-minute window rather
    than replaying history. Only trusted projects fire, exactly like the task
    scheduler.
    """
    for err in snap.cron_errors:
        if err in snap.mem.cron_warned:
            continue
        snap.mem.cron_warned.add(err)
        actions.append(Action(NOTE, None, "cron config ignored", err))

    for job in snap.crons:
        if job.project not in snap.trusted:
            continue
        key = (job.project, job.name)
        prev = snap.mem.cron_last.get(key)
        if prev is None:
            prev = snap.now - 60
        slot = cron.due_slot(job.spec, prev, snap.now)
        snap.mem.cron_last[key] = snap.now
        if slot is None:
            continue
        snap.mem.cron_slot[key] = slot
        actions.append(Action(
            CRON, job.name, f"scheduled {job.schedule}",
            detail=time.strftime("%Y-%m-%d %H:%M", time.localtime(slot)),
            project=job.project, worktree=job.worktree or None,
            start=job.worktree or None, port=snap.port, cron=job, slot=slot,
        ))


def _deps_satisfied(tasks: list[state.TaskState], t: state.TaskState) -> bool:
    """A todo task dispatches only when every dependency is archived (or was
    never declared — a missing slug cannot block). An open task with the same
    name, or one reset back to `todo`, leaves the dependency unsatisfied. An
    open declaration beats an archived generation: a reused slug's old archive
    does not satisfy a dependent that must wait for the new generation."""
    if not t.dependencies:
        return True
    archived = {x.name for x in tasks if x.archived}
    declared_open = {x.name for x in tasks if x.declared and not x.archived}
    for dep in t.dependencies:
        if dep in declared_open:
            return False
        if dep not in archived:
            continue
    return True


class Supervisor:
    def __init__(self, project: str | None = None, roots: list[str] | None = None,
                 dry_run: bool = False) -> None:
        self.project = project
        self.roots = roots
        self.dry_run = dry_run
        self.mem = LoopState()
        self._projects: dict[str, Path] = {}
        self._projects_at = 0.0
        self._verify_log: list[str] = []
        self._session_map: dict[str, tuple[str, str, str]] = {}
        self._watcher: sse.EventWatcher | None = None
        self._cron_saved_minute = -1
        self._load_cron_state()

    def _load_cron_state(self) -> None:
        """Restore each job's last-check/last-slot from orch's private state, so
        a daemon restart can tell which occurrences it missed and which it
        already fired. A missing or corrupt file is simply "nothing checked
        yet" - the session title still prevents a replay."""
        try:
            raw = json.loads((server.state_dir() / CRON_STATE_NAME).read_text())
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for project, jobs in raw.items():
            if not isinstance(jobs, dict):
                continue
            for name, entry in jobs.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    check = int(entry.get("last_check") or 0)
                except (TypeError, ValueError):
                    continue
                if check > 0:
                    self.mem.cron_last[(str(project), str(name))] = check
                try:
                    slot = int(entry.get("last_slot") or 0)
                except (TypeError, ValueError):
                    slot = 0
                if slot > 0:
                    self.mem.cron_slot[(str(project), str(name))] = slot

    def _save_cron_state(self, snap: Snapshot) -> None:
        """Persist the jobs' last-check/last-slot in one atomic write. It is
        written at most once a minute (or immediately after a fire) rather than
        on every one-second tick."""
        if not snap.crons and not self.mem.cron_last:
            return
        data: dict[str, dict[str, dict[str, int]]] = {}
        for job in snap.crons:
            key = (job.project, job.name)
            entry = {"last_check": int(snap.mem.cron_last.get(key, snap.now))}
            slot = snap.mem.cron_slot.get(key)
            if slot:
                entry["last_slot"] = int(slot)
            data.setdefault(job.project, {})[job.name] = entry
        path = server.state_dir() / CRON_STATE_NAME
        tmp = path.with_name(path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
            tmp.replace(path)
        except OSError:
            pass

    def start_event_watcher(self) -> None:
        self._watcher = sse.EventWatcher(resolver=self._session_owner)
        self._watcher.start()

    def stop_event_watcher(self) -> None:
        if self._watcher is not None:
            self._watcher.stop()

    def _session_owner(self, session_id: str) -> tuple[str, str, str] | None:
        return self._session_map.get(session_id)

    def _discover(self) -> dict[str, Path]:
        now = time.monotonic()
        if not self._projects or now - self._projects_at > 60:
            found = state.discover_projects(self.roots)
            if self.project:
                filtered = {k: v for k, v in found.items() if k == self.project}
                if not filtered:
                    proj = state.Project.from_common(self.project)
                    if proj is not None and proj.orch_dir is not None:
                        filtered = {str(proj.common): proj.orch_dir}
                found = filtered
            self._projects = found
            self._projects_at = now
        return self._projects

    def snapshot(self) -> Snapshot:
        st = server.status()
        port = (st.get("port") if st.get("running")
                and not st.get("unresponsive") else None)

        tasks: list[state.TaskState] = []
        policies: dict[str, state.SchedulerPolicy] = {}
        session_map: dict[str, tuple[str, str, str]] = {}
        crons: list[cron.CronJob] = []
        cron_errors: list[str] = []
        for common, orch in self._discover().items():
            # The discovery walk is cached for a minute, and its entry for a
            # project is one worktree's .orchestration directory. A task
            # teardown can remove that worktree inside the window, and reading
            # the vanished path would silently fall back to base "main" - which
            # makes the real base scan as a task. Re-resolve against the live
            # worktrees every cycle; the cached path is only the last resort.
            live = state.Project.from_common(common)
            if live is not None and live.orch_dir is not None:
                proj = live
            else:
                proj = state.Project(Path(common), orch,
                                     state.base_from_config(orch))
            proj_tasks = proj.scan(port)
            tasks.extend(proj_tasks)
            for t in proj_tasks:
                if t.worktree:
                    for sid in t.session_ids:
                        session_map.setdefault(sid, (common, proj.base, t.worktree))
            cfg = state.committed_config(common, proj.base)
            pol = state.scheduler_from_config(cfg)
            if pol.enabled:
                pol.start = proj.base_worktree
            policies[str(common)] = pol
            jobs, errors = cron.jobs_from_config(
                cfg, str(common), proj.base_worktree, proj.base)
            crons.extend(jobs)
            cron_errors.extend(errors)
        self._session_map = session_map

        return Snapshot(
            now=int(time.time()),
            server_running=bool(st.get("running")),
            server_unresponsive=bool(st.get("unresponsive")),
            port=port,
            tasks=tasks,
            mem=self.mem,
            policies=policies,
            trusted=state.trusted_projects(),
            global_max=state.machine_budget(),
            settle_budget=state.machine_settle_budget() or SETTLE_BUDGET_S,
            crons=crons,
            cron_errors=cron_errors,
        )

    def _verify_failed(self, a: Action, v: verify.Result,
                       log: list[str]) -> None:
        """Count a verification failure, inject it into the task's own session
        when there is one, and escalate to a human once the cap is spent."""
        key = (a.project or "", a.task or "")
        retries = self.mem.retries.get(key, 0) + 1
        self.mem.retries[key] = retries
        self.mem.fingerprint[key] = state.fingerprint(Path(a.worktree or ""))
        self.mem.last_fail[key] = int(time.time())
        self.mem.injected_at[key] = int(time.time())
        cap = a.retry_cap or 3

        if retries >= cap:
            log.append(f"{a.task} -> needs-review (retries-exhausted "
                       f"{retries}/{cap})")
            log.extend(self._fire_hook("needs-review", _hook_env(a), _hook_cwd(a)))
            self.mem.wait_until[key] = int(time.time()) + REVIEW_BACKOFF_S
            self.mem.fingerprint.pop(key, None)
            return

        if not a.session_ids:
            log.append(f"{a.task} -> needs-review (verification failed, no session left "
                       f"to retrigger)")
            log.extend(self._fire_hook("needs-review", _hook_env(a), _hook_cwd(a)))
            self.mem.wait_until[key] = int(time.time()) + REVIEW_BACKOFF_S
            return

        text = (
            f"The `session-idle` verification hook failed (attempt {retries}/{cap}). "
            f"Fix these, then continue:\n\n```\n{v.detail}\n```"
        )
        if not a.port:
            log.append(f"{a.task} -> needs-review (no server to inject into)")
            log.extend(self._fire_hook("needs-review", _hook_env(a), _hook_cwd(a)))
            self.mem.wait_until[key] = int(time.time()) + REVIEW_BACKOFF_S
            return
        try:
            prompt_async(a.port, a.session_ids[0], text)
            log.append(f"injected failure (attempt {retries}/{cap}) into "
                       f"session {a.session_ids[0]}")
        except Exception as e:  # noqa: BLE001
            log.append(f"could not inject: {e}")
            self.mem.wait_until[key] = int(time.time()) + RETRIGGER_GRACE_S

    def _prompt_catchup(self, a: Action, log: list[str]) -> bool:
        """Tell the agent that owns the task worktree to finish a rebase that
        stopped on conflicts. It is the session already bound to that worktree;
        a fresh one is created only when the task has none left."""
        key = (a.project or "", a.task or "")
        wt = Path(a.worktree or "")
        if not a.port:
            log.append("no shared server to tell the task's agent about the "
                       "rebase conflict")
            return False
        sid = a.session_ids[0] if a.session_ids else ""
        if not sid:
            try:
                sid = agent.ensure_task(a.port, wt, a.task or "")
                log.append(f"task {a.task} has no live session; using {sid} "
                           f"in its worktree")
            except Exception as e:  # noqa: BLE001
                log.append(f"could not find or create the task's session: {e}")
                return False
        try:
            prompt_async(a.port, sid,
                         dispatch.catchup_prompt(a.task or "", a.base or "main"))
        except Exception as e:  # noqa: BLE001
            log.append(f"could not prompt session {sid} about the rebase "
                       f"conflict: {e}")
            return False
        attempts = self.mem.catchup_retries.get(key, 0) + 1
        self.mem.catchup_retries[key] = attempts
        self.mem.catchup_prompted[key] = int(time.time())
        self.mem.catchup_progress[key] = state._rebase_progress(wt)
        log.append(f"told session {sid} (attempt {attempts}/{a.retry_cap or 3}) "
                   f"to resolve the rebase conflict in its worktree")
        return True

    def _catch_up(self, a: Action, log: list[str]) -> tuple[bool, bool]:
        """Rebase the task branch onto base when base has moved ahead. Return
        (carry_on, rebased). carry_on is False when this attempt must stop (a
        conflict was left for the task's own agent, or the rebase failed)."""
        key = (a.project or "", a.task or "")
        wt = Path(a.worktree or "")
        project = Path(a.project or "")
        base = a.base or "main"
        branch = a.branch or ""
        if not branch or not wt.is_dir():
            return True, False
        if state._rebasing(wt):
            cap = a.retry_cap or 3
            now = int(time.time())
            progress = state._rebase_progress(wt)
            previous = self.mem.catchup_progress.get(key)
            if previous is not None and progress != previous:
                # The rebase step advanced: the agent committed a resolution or
                # continued past a commit. That is progress, not a stuck prompt,
                # so a fresh stop at the next conflict may prompt immediately.
                log.append(f"{a.task} -> the rebase advanced; resetting the "
                           f"stuck count")
                self.mem.catchup_retries.pop(key, None)
                self.mem.catchup_prompted.pop(key, None)
            self.mem.catchup_progress[key] = progress

            attempts = self.mem.catchup_retries.get(key, 0)
            if attempts >= cap:
                log.append(f"{a.task} -> needs-review (rebase conflict "
                           f"unresolved after {attempts} prompt(s))")
                log.extend(self._fire_hook("needs-review", _hook_env(a), _hook_cwd(a)))
                self.mem.wait_until[key] = int(time.time()) + REVIEW_BACKOFF_S
                return False, False
            last = self.mem.catchup_prompted.get(key, 0)
            if last and now - last < RETRIGGER_GRACE_S:
                # The session is idle (decide only gets here when it is), but
                # give the queued turn a moment before nudging again.
                log.append(f"{a.task} -> waiting for the task's agent to finish "
                           f"the rebase")
                self.mem.wait_until[key] = int(time.time()) + RETRIGGER_GRACE_S
                return False, False
            self._prompt_catchup(a, log)
            self.mem.wait_until[key] = int(time.time()) + RETRIGGER_GRACE_S
            return False, False

        self.mem.catchup_prompted.pop(key, None)
        self.mem.catchup_progress.pop(key, None)
        self.mem.catchup_retries.pop(key, None)
        if not state._diff(project, base, branch):
            # Nothing of the task's own to carry: an empty branch is the
            # existing "held for review" case, never a rebase.
            return True, False
        if not state._behind(project, base, branch):
            return True, False
        if state._dirty(wt):
            log.append("the worktree became dirty; not rebasing")
            self.mem.wait_until[key] = int(time.time()) + RETRIGGER_GRACE_S
            return False, False

        r = merge.rebase_onto(wt, base)
        for s in r.steps:
            log.append(s)
        for p in r.problems:
            log.append(f"! {p}")
        if r.ok:
            return True, True
        if r.conflicted:
            self._prompt_catchup(a, log)
        self.mem.wait_until[key] = int(time.time()) + RETRIGGER_GRACE_S
        return False, False

    def _verify(self, a: Action) -> None:
        key = (a.project or "", a.task or "")
        self.mem.verifying_until.pop(key, None)
        log: list[str] = []
        wt = Path(a.worktree or "")
        sid = a.session_ids[0] if a.session_ids else ""

        # A rebase left in progress is not "dirty work to verify": the tree is
        # mid-integration. Hand it back to the task's own agent and wait; never
        # run the acceptance hook against half-resolved conflicts.
        if state._rebasing(wt):
            self._catch_up(a, log)
            self._verify_log = log
            return

        v = verify.run(wt, "session-idle", base=a.base or "main",
                       session_id=sid)
        log.append(f"verify {v.summary}")

        if v.outcome == verify.NO_VERIFY:
            log.append(f"{a.task} -> no verification hook committed; the work is "
                       f"accepted without verification")
            _commit_dirty(wt, "orch: accepted without verification")
        elif not v.justifies_done:
            self._verify_failed(a, v, log)
            self._verify_log = log
            return

        self.mem.retries.pop(key, None)
        self.mem.fingerprint.pop(key, None)
        self.mem.last_fail.pop(key, None)
        self.mem.settled_at.pop(key, None)
        if state._dirty(wt):
            log.append("the work is still uncommitted after acceptance; "
                       "reviewing rather than merging")
            log.extend(self._fire_hook("needs-review", _hook_env(a), _hook_cwd(a)))
            self.mem.wait_until[key] = int(time.time()) + REVIEW_BACKOFF_S
            self._verify_log = log
            return
        if not state._diff(Path(a.project or ""), a.base or "main",
                           a.branch or ""):
            r = merge.remove_task(Path(a.project or ""), a.task or "",
                                  a.branch or "",
                                  Path(a.worktree) if a.worktree else None,
                                  a.base or "main")
            for s in r.steps:
                log.append(s)
            for p in r.problems:
                log.append(f"! {p}")
            if not r.ok:
                self.mem.wait_until[key] = int(time.time()) + MERGE_BACKOFF_S
            else:
                log.extend(self._fire_hook("removed", _hook_env(a), _hook_cwd(a)))
            self._verify_log = log
            return
        if a.wait_human_merge:
            log.append(f"{a.task} -> awaiting your merge (wait_human_merge)")
            self._verify_log = log
            return

        base_wt = state._base_worktree(Path(a.project or ""), a.base or "main")
        if base_wt is not None and state._dirty(base_wt):
            log.append("the base worktree has uncommitted work; refusing to "
                       "catch up or merge over it")
            log.extend(self._fire_hook("needs-review", _hook_env(a), _hook_cwd(a)))
            self.mem.wait_until[key] = int(time.time()) + REVIEW_BACKOFF_S
            self._verify_log = log
            return

        # Base may have advanced while the agent worked or while verification
        # ran. Rebase onto it in the task worktree, then verify the integrated
        # tree again: integration is exactly where a green branch can break.
        carry_on, rebased = self._catch_up(a, log)
        if not carry_on:
            self._verify_log = log
            return
        if rebased:
            if state._behind(Path(a.project or ""), a.base or "main",
                             a.branch or "") or state._rebasing(wt):
                log.append("the branch did not settle onto base; not merging")
                self.mem.wait_until[key] = int(time.time()) + RETRIGGER_GRACE_S
                self._verify_log = log
                return
            v2 = verify.run(wt, "session-idle", base=a.base or "main",
                            session_id=sid)
            log.append(f"verify (after catch-up) {v2.summary}")
            if v2.outcome == verify.NO_VERIFY:
                _commit_dirty(wt, "orch: accepted without verification")
            elif not v2.justifies_done:
                self._verify_failed(a, v2, log)
                self._verify_log = log
                return
            if state._dirty(wt):
                log.append("the work is still uncommitted after catch-up; "
                           "reviewing rather than merging")
                log.extend(self._fire_hook("needs-review", _hook_env(a), _hook_cwd(a)))
                self.mem.wait_until[key] = int(time.time()) + REVIEW_BACKOFF_S
                self._verify_log = log
                return

        r = merge.merge_and_cleanup(Path(a.project or ""), a.task or "",
                                    a.branch or "", wt, a.base or "main")
        for s in r.steps:
            log.append(s)
        for p in r.problems:
            log.append(f"! {p}")
        if not r.ok:
            if r.retry:
                log.append("base moved again; catching up on the next settle")
            else:
                self.mem.wait_until[key] = int(time.time()) + MERGE_BACKOFF_S
        else:
            log.extend(self._fire_hook("merged", _hook_env(a), _hook_cwd(a)))
        self._verify_log = log

    def _fire_cron(self, a: Action) -> list[str]:
        """Open a session for one due slot and queue its prompt. The title
        carries the slot, so running this twice is harmless; an active previous
        run is skipped unless the job explicitly allows overlap."""
        log: list[str] = []
        job = a.cron
        if job is None:
            return log
        if not a.port:
            log.append(f"-> {job.name}: no shared opencode service to open the session on")
            return log
        if not a.start or not os.path.isdir(a.start):
            log.append(f"-> {job.name}: no base worktree to bind the session to")
            return log
        wt = os.path.realpath(a.start)
        title = f"{cron.TITLE_PREFIX}{job.name}:{a.slot}"
        sessions = harness.sessions(a.port, directory=wt)
        if any(str(s.get("title") or "") == title for s in sessions):
            log.append(f"-> {title} already exists; skipping")
            return log
        if job.overlap != "allow":
            active = harness.active_sessions(a.port)
            if any(str(s.get("title") or "").startswith(job.title_prefix)
                   and str(s.get("id") or "") in active for s in sessions):
                log.append(f"-> {job.name} is still running; skipping this slot")
                return log
        try:
            sess = harness.create_session(a.port, wt, title=title,
                                          agent=job.agent, model=job.model)
            sid = str((sess or {}).get("id") or "")
            if not sid:
                raise harness.HarnessError("the server did not return a session id")
            prompt_async(a.port, sid, job.prompt)
        except Exception as e:  # noqa: BLE001
            log.append(f"-> could not open {title}: {e}")
            return log
        log.append(f"-> opened {title} session={sid}")
        log.extend(self._fire_hook(
            "cron-fired",
            _hook_env(a, {"ORCH_CRON_SLOT": str(a.slot)}),
            _hook_cwd(a),
        ))
        return log

    def _dispatch(self, a: Action) -> list[str]:
        key = (a.project or "", a.task or "")
        log: list[str] = []
        if not a.start:
            log.append(f"-> {a.task}: no base worktree to dispatch from")
            self.mem.dispatch_backoff[key] = int(time.time()) + DISPATCH_BACKOFF_S
            return log
        r = dispatch.start(Path(a.start), a.task or "")
        for s in r.steps:
            log.append(s)
        if r.ok:
            self.mem.dispatch_backoff.pop(key, None)
            self.mem.dispatch_error.pop(key, None)
            log.extend(self._fire_hook("dispatched", _hook_env(a), _hook_cwd(a)))
        else:
            for p in r.problems:
                log.append(f"! {p}")
            self.mem.dispatch_backoff[key] = int(time.time()) + DISPATCH_BACKOFF_S
            self.mem.dispatch_error[key] = (r.problems[-1] if r.problems
                                            else "dispatch failed")
            log.extend(self._fire_hook("dispatch-failed", _hook_env(a),
                                       _hook_cwd(a)))
        return log

    def _resolve(self, a: Action) -> list[str]:
        key = (a.project or "", a.task or "")
        log: list[str] = []
        if not a.start:
            log.append(f"-> {a.task}: no base worktree to resolve in; retrying later")
            return log
        r = dispatch.start_resolve(Path(a.start), a.task or "")
        for s in r.steps:
            log.append(s)
        if not r.ok:
            for p in r.problems:
                log.append(f"! {p}")
            self.mem.resolve_at[key] = int(time.time())
            log.extend(self._fire_hook("resolve-failed", _hook_env(a),
                                       _hook_cwd(a)))
        return log

    def _fire_hook(self, event: str, env: dict[str, str],
                   cwd: Path | None = None) -> list[str]:
        env = {**env, "ORCH_EVENT": event}
        try:
            pid = hooks.run(event, env, cwd)
        except OSError as e:
            return [f"global hook {event} could not spawn: {e}"]
        if pid is not None:
            return [f"fired global hook {event} pid={pid}"]
        return []

    def _hook_log(self, event: str, env: dict[str, str],
                  cwd: Path | None = None) -> list[str]:
        return [f"  -> {l}" for l in self._fire_hook(event, env, cwd)]

    def apply(self, actions: list[Action]) -> list[str]:
        log: list[str] = []
        for a in actions:
            where = f"[{project_label(a.project)}] " if a.project else ""
            log.append(f"{a.kind}: {where}{a.task or '-'} - {a.reason}"
                       + (f" ({a.detail})" if a.detail else ""))
            if self.dry_run:
                continue
            if a.kind == RESTART_SERVER:
                try:
                    info = server.restart()
                    log.append(f"  -> restarted shared opencode service pid={info.pid} {info.url}")
                    log.extend(self._hook_log("restart-server", _hook_env(a)))
                except (RuntimeError, TimeoutError, OSError) as e:
                    log.append(f"  -> could not restart the shared opencode service: {e}")
            elif a.kind == ALERT:
                if not a.blocked:
                    log.append(f"  -> alert: {a.reason} ({a.detail})")
                    log.extend(self._hook_log("alert", _hook_env(a), _hook_cwd(a)))
                for b in a.blocked:
                    if b.request_id in self.mem.alerted:
                        continue
                    self.mem.alerted.add(b.request_id)
                    log.append(f"  -> alert {b.request_id}: {b.kind} {b.detail}")
                    env = _hook_env(a, {
                        "ORCH_REQUEST_ID": b.request_id,
                        "ORCH_SESSION_ID": b.session_id,
                        "ORCH_KIND": b.kind,
                    })
                    log.extend(self._hook_log("alert", env, _hook_cwd(a)))
            elif a.kind == NEEDS_REVIEW:
                log.append(f"  -> {a.task} needs-review ({a.reason})")
                log.extend(self._hook_log("needs-review", _hook_env(a), _hook_cwd(a)))
            elif a.kind == CLEAR_ORPHANED and a.port and a.worktree:
                for ask in a.orphaned:
                    rid = str(ask.get("id") or ask.get("requestID") or "")
                    sid = str(ask.get("sessionID") or "")
                    if not rid or not sid or rid in self.mem.cleared:
                        continue
                    try:
                        harness.reply_permission(a.port, sid, rid, "reject")
                        self.mem.cleared.add(rid)
                        log.append(f"  -> cleared orphaned ask {rid}")
                    except Exception as e:  # noqa: BLE001
                        log.append(f"  -> could not clear orphaned ask {rid}: {e}")
            elif a.kind == CRON:
                log.extend(f"  -> {l}" for l in self._fire_cron(a))
            elif a.kind == DISPATCH and a.project:
                log.extend(f"  -> {l}" for l in self._dispatch(a))
            elif a.kind == RESOLVE and a.project:
                log.extend(f"  -> {l}" for l in self._resolve(a))
            elif a.kind == VERIFY:
                self._verify(a)
                log.extend(f"  -> {l}" for l in self._verify_log)
            elif a.kind == MERGE and a.project:
                r = merge.merge_and_cleanup(Path(a.project), a.task or "",
                                            a.branch or "", Path(a.worktree or ""),
                                            a.base or "main")
                for s in r.steps:
                    log.append(f"  -> {s}")
                for p in r.problems:
                    log.append(f"  -> ! {p}")
                if r.ok:
                    log.extend(self._hook_log("merged", _hook_env(a), _hook_cwd(a)))
                else:
                    self.mem.wait_until[(a.project, a.task or "")] = \
                        int(time.time()) + MERGE_BACKOFF_S
            elif a.kind == REMOVE and a.project:
                r = merge.remove_task(Path(a.project), a.task or "",
                                      a.branch or "",
                                      Path(a.worktree) if a.worktree else None,
                                      a.base or "main")
                for s in r.steps:
                    log.append(f"  -> {s}")
                for p in r.problems:
                    log.append(f"  -> ! {p}")
                if r.ok:
                    log.extend(self._hook_log("removed", _hook_env(a), _hook_cwd(a)))
        return log

    def step(self) -> list[str]:
        snap = self.snapshot()
        actions = decide(snap)
        log = self.apply(actions)
        minute = snap.now // 60
        if not self.dry_run and (minute != self._cron_saved_minute
                                 or any(a.kind == CRON for a in actions)):
            self._save_cron_state(snap)
            self._cron_saved_minute = minute
        return log


def _stale_target() -> Path | None:
    """The installed `bin/orch` to re-exec onto, or None when this daemon
    already runs the install (or none exists)."""
    try:
        from . import install as install_mod

        canonical = install_mod.install_dir() / "bin" / "orch"
        if not canonical.is_file():
            return None
        mine_root = Path(__file__).resolve().parents[2]
        if mine_root.resolve() == install_mod.install_dir().resolve():
            return None
        return canonical
    except Exception:
        return None


def _reexec_if_stale(project: str | None, interval: float,
                     once: bool, dry_run: bool, sse: bool) -> None:
    """Re-exec onto the installed copy when running from a stale tree."""
    canonical = _stale_target()
    if canonical is None:
        return
    try:
        from . import custom_tools

        custom_tools.ensure()
        argv = [str(canonical), "daemon", "run",
                "--interval", str(interval)]
        if project:
            argv += ["--directory", project]
        if once:
            argv.append("--once")
        if dry_run:
            argv.append("--dry-run")
        if not sse:
            argv.append("--no-sse")
        print(f"orch daemon: running from {Path(__file__).resolve().parents[2]}, "
              f"canonical install is {canonical.parent.parent}; re-exec'ing so "
              f"the supervisor enforces the installed code", flush=True)
        os.execv(str(canonical), argv)
    except Exception as e:  # never let a re-exec failure take the loop down
        print(f"orch daemon: could not re-exec onto the installed copy: {e}",
              file=sys.stderr, flush=True)


def run(project: str | None = None, roots: list[str] | None = None,
        interval: float = 1.0, once: bool = False,
        dry_run: bool = False, sse: bool = True) -> int:
    if not dry_run:
        _reexec_if_stale(project, interval, once, dry_run, sse)
    sup = Supervisor(project=project, roots=roots, dry_run=dry_run)
    scope = project_label(project) if project else "every discovered project"
    _emit(f"orch daemon: supervising {scope}, every {interval:g}s")
    if sse and not once and not dry_run:
        sup.start_event_watcher()
        _emit("orch daemon: listening on the shared opencode service's "
              "/api/event stream for per-event hooks")
    try:
        while True:
            for line in sup.step():
                _emit(line)
            if sup._watcher is not None:
                for line in list(sup._watcher.lines):
                    _emit(line)
                sup._watcher.lines.clear()
            if once:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0
    finally:
        sup.stop_event_watcher()


UNIT_NAME = "orch-daemon.service"
UNIT = """\
[Unit]
Description=orch supervisor - settles tasks, runs verification hooks, retriggers agents, merges and archives
Documentation=https://github.com/AceCodePt/opencode-orchestrator
After=network-online.target

[Service]
Type=simple
# The daemon must be able to (re)start the shared opencode service, which spawns
# `opencode`. systemd's default PATH does not include the user's shell PATH
# (e.g. ~/.opencode/bin), so the install-time environment is baked in. This
# also carries ORCH_ROOTS when the owner set it, so supervised roots survive
# an install.
{env}
ExecStart={orch} daemon run --interval {interval:g}
# Restart always, not on-failure: a supervisor that has exited cleanly is still a
# supervisor that is not supervising, and nothing else notices its absence.
Restart=always
RestartSec=5
# Journald already timestamps and rotates, so the daemon logs plainly to stdout.
StandardOutput=journal
StandardError=journal
# Never kill the shared opencode service or a running agent when the unit stops: they are
# started with start_new_session and deliberately outlive this process.
KillMode=process

[Install]
WantedBy=default.target
"""


def unit_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user" / UNIT_NAME


def _dedup_path(path: str) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for entry in path.split(":"):
        if entry and entry not in seen:
            seen.add(entry)
            out.append(entry)
    return ":".join(out)


def unit_text(interval: float = 1.0) -> str:
    env = {"HOME": os.environ.get("HOME") or str(Path.home()),
           "PATH": _dedup_path(os.environ.get("PATH")
                               or "/usr/local/bin:/usr/bin:/bin")}
    roots = os.environ.get("ORCH_ROOTS")
    if roots:
        env["ORCH_ROOTS"] = roots
    lines = "\n".join(f"Environment={k}={v}" for k, v in env.items())
    return UNIT.format(orch=server.orch_bin(), interval=interval, env=lines)


def _run_config_cmd(cmd: list[str], out: list[str]) -> None:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if p.returncode == 0:
            out.append(f"ok: {' '.join(cmd)}")
        else:
            out.append(f"FAILED: {' '.join(cmd)}: "
                       f"{(p.stderr or p.stdout).strip()[:200]}")
    except (OSError, subprocess.TimeoutExpired) as e:
        out.append(f"FAILED: {' '.join(cmd)}: {e}")


OPENCODE_DENY_RULES = {
    "**/.orchestration/**": "deny",
    "$HOME/.config/opencode/opencode.json": "deny",
}


def opencode_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "opencode" / "opencode.json"


def install_opencode_deny() -> tuple[bool, str]:
    """Merge deny rules for `.orchestration/**` into the machine-level opencode
    config, so no project agent can edit its own orchestration through the
    edit/write/patch tools. Appended last: permission rules are evaluated in
    order with the last matching rule winning."""
    p = opencode_config_path()
    cfg: dict = {}
    if p.exists():
        try:
            raw = json.loads(p.read_text())
        except (OSError, ValueError):
            return False, f"could not read {p}; leaving it untouched"
        if not isinstance(raw, dict):
            return False, f"{p} is not a JSON object; leaving it untouched"
        cfg = raw
    perm = cfg.get("permission")
    if not isinstance(perm, dict):
        perm = {}
    edit = perm.get("edit")
    if not isinstance(edit, dict):
        edit = {}
    for key in OPENCODE_DENY_RULES:
        edit.pop(key, None)
    for key, val in OPENCODE_DENY_RULES.items():
        edit[key] = val
    perm["edit"] = edit
    cfg["permission"] = perm
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, indent=2) + "\n")
    return True, f"deny rules for .orchestration/** written to {p}"


def install(interval: float = 1.0, enable: bool = True) -> list[str]:
    out: list[str] = []
    path = unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit_text(interval))
    out.append(f"wrote {path}")

    ok, msg = install_opencode_deny()
    out.append(msg)

    if not enable:
        out.append("not enabled. To finish:")
        out.append("  systemctl --user daemon-reload")
        out.append(f"  systemctl --user enable --now {UNIT_NAME}")
        out.append(f"  loginctl enable-linger {os.environ.get('USER', '$USER')}")
        return out

    for cmd in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", UNIT_NAME],
        ["loginctl", "enable-linger", os.environ.get("USER") or ""],
    ):
        _run_config_cmd(cmd, out)
    out.extend(restart())
    return out


def restart() -> list[str]:
    """Bounce the daemon so it re-reads the unit and loads the installed code."""
    out: list[str] = []
    _run_config_cmd(["systemctl", "--user", "restart", UNIT_NAME], out)
    return out


def uninstall(wipe_state: bool = True) -> list[str]:
    """Remove every config-level trace of orch. Never touches a project's
    tracked `.orchestration/`; that belongs to the project, and only the
    project removes it."""
    out: list[str] = []
    path = unit_path()

    if path.exists():
        out.append(f"removing {path}")
        for cmd in (
            ["systemctl", "--user", "stop", UNIT_NAME],
            ["systemctl", "--user", "disable", UNIT_NAME],
            ["systemctl", "--user", "daemon-reload"],
        ):
            _run_config_cmd(cmd, out)
        try:
            path.unlink()
            out.append(f"removed {path}")
        except OSError as e:
            out.append(f"FAILED: remove {path}: {e}")
    else:
        out.append(f"no unit at {path}")

    _run_config_cmd(["loginctl", "disable-linger", os.environ.get("USER") or ""], out)

    if server.current() is not None:
        out.append("left the shared opencode service running (it is shared "
                   "with your own opencode clients; `opencode service stop` "
                   "stops it)")
    else:
        out.append("no shared opencode service running")

    state_dir = server.state_dir()
    if wipe_state and state_dir.exists():
        import shutil

        shutil.rmtree(state_dir)
        out.append(f"removed state {state_dir}")
    elif state_dir.exists():
        out.append(f"kept state {state_dir} (--keep-state)")
    else:
        out.append("no state to remove")

    out.append("left every project's .orchestration/ alone")
    return out


def unit_status() -> dict:
    if not unit_path().exists():
        return {"installed": False}
    info: dict = {"installed": True, "unit": str(unit_path())}
    for prop in ("ActiveState", "SubState", "UnitFileState", "ExecMainPID"):
        try:
            p = subprocess.run(
                ["systemctl", "--user", "show", "-p", prop, "--value", UNIT_NAME],
                capture_output=True, text=True, timeout=10,
            )
            info[prop] = p.stdout.strip() if p.returncode == 0 else "?"
        except (OSError, subprocess.TimeoutExpired):
            info[prop] = "?"
    try:
        p = subprocess.run(["loginctl", "show-user", os.environ.get("USER") or "",
                            "-p", "Linger", "--value"],
                           capture_output=True, text=True, timeout=10)
        info["linger"] = p.stdout.strip() == "yes"
    except (OSError, subprocess.TimeoutExpired):
        info["linger"] = None
    return info
