# Decisions and rationale

The code in this repository is deliberately comment-free. The reasoning that used to
live inline lives here instead. `docs/architecture.md` is the design; this file records
the decisions and measured lessons the code embodies, organised by module so a change
in one source file has one place to check.

## Cross-cutting

- **`orch` is stdlib-only Python.** It must run on a box that is a pinned-binary
  environment, so a dependency tree is a liability.
- **The repo is the state; there is no store.** Task intent and status are derived
  from git, runtime facts from `/proc` and the shared opencode service, and only transient
  bookkeeping (retries, settle timers, alert dedup) lives in the daemon's memory. A
  copy of task state elsewhere — a database, a registry file — was built once and
  removed: a cache that is reconciled lazily drifts, and drift was the failure this
  design exists to prevent. The cost is a slightly weaker guarantee (retries reset on
  daemon restart), which is accepted because `needs-review` is recomputed, never
  stored.
- **Silence that reads as health is the failure mode this project exists to prevent.**
  Most of the decisions below are that sentence applied somewhere specific.
- **The repo is the tracker; GitHub issues are not.** Work is tracked in the
  project's own `tasks/` — a spec file, a branch as the claim, the daemon as the
  verification and merge — with ordering expressed as `dependencies:` front matter. The
  earlier workflow that drove an external issue tracker (GitHub issues, triage
  labels, blocking links, agent briefs as comments) was removed: a second tracker
  was a second store, and every answer drifted toward the repo. What survived is
  GitHub as *hosting only*: `orch project create` still pushes a private repo, but
  nothing reads or writes issues, labels, or PRs.

## `state.py`

- **A branch is the claim.** `refs/heads/<name>` existing *is* the task being claimed
  — atomic, reviewable, and impossible to drift. Status transitions that used to be
  database writes are now git operations.
- **Project discovery scans live.** `fd` (falling back to `find`) walks `$HOME` and
  `/mnt` (env `ORCH_ROOTS`) for `.orchestration/` dirs, bounded depth, pruning
  `.git`/`node_modules`/`.local`/`.cache`. The filesystem is the source of truth, so
  a freshly mounted disk or `orch init` is picked up within the next scan. `locate`
  was rejected precisely because it is a *snapshot* — the stale-cache pattern this
  design removes.
- **Dispatch is a server session, not a subprocess.** Task agents are created with
  `POST /api/session` (with `location.directory`) plus `prompt`, so there is no `opencode run`
  process to scan for or kill. A hand-opened opencode TUI attaches to the
  same shared opencode service and cannot create a second claim — the branch is the claim.
- **The base branch is excluded from the task set.** `main` is an integration branch,
  not a task; only branches other than base are claims. The exclusion is by what the
  worktree *is*, not only by the project's resolved base: any worktree whose own
  `.orchestration/config.json` names it as `baseBranch` is never a task. This matters
  when the base cannot be resolved — the discovery walk caches one worktree's
  `.orchestration` path for a minute, and a task teardown can remove that worktree
  inside the window, after which reading the vanished path silently fell back to
  `main`. The real base branch then scanned as a settled task and was rebased onto
  `main`. The snapshot now re-resolves the project from the live worktrees every
  cycle, the scan excludes declared bases, and `rebase_onto`/`merge_and_cleanup`/
  `reset_task`/`remove_task` refuse a base worktree outright.
- **`project base` is clone-parity, and it is non-destructive.** Repointing an
  existing project's base branch (`orch project base <branch>`) makes it behave as if
  it had been cloned with `--base <branch>` — the same semantics, so there is one
  rule for what the base branch means no matter how the project got it. The branch
  must **already exist** (the command never auto-creates one) and the old base branch
  is **not removed** — it stays in place as an ordinary checkout, which is a deliberate
  choice: repointing changes only which branch is *base*, never the branch's existence.
  It is a single per-project base repoint, not multi-environment support.
- **A clone adopts the base branch the repo declares.** When a repo already ships
  `.orchestration/config.json`, `orch project clone` reads its `baseBranch` (from
  `main` when present, else the clone's default branch) and checks that branch out
  as the base — the same choice `--base <branch>` would make, but automatic. The
  declaration is used **only if that branch exists in the clone**; a stale one is
  ignored (fall back to `main`, then the interactive pick, then refusal), and
  `--base` always overrides. This is why the base worktree is named for the base
  branch rather than the repo's default, and it is the clone-side counterpart to
  `project base`'s clone-parity rule.
- **Archived tasks still scan.** The spec moves to `archive/`, so `task list
  --status all` shows them as archived rather than silently forgetting the
  project's history.
- **The scan never writes** — it is the sensing half, safe to run when the daemon is
  broken.

## `daemon.py`

- **Policy is pure; the executor is thin.** `decide()` takes a snapshot and returns
  actions; the verification hook runs, the injection happens, the merge lands in
  `apply()`. That
  is the only reason budgets, retries and settle rules are testable at all.
- **The git state is the verdict.** The agent declares done by committing its work;
  a committed, clean, diffing branch is the signal, and nothing is stored anywhere else
  to record it. The daemon still runs the verification hook itself before merging —
  "clean + committed" alone never stands in for a verification the daemon performed.
- **The hook commits on pass** (idempotently), so a passing task leaves
  a clean, committed, diffing branch even when the agent did not commit everything. The
  agent decides when it believes the work is done and commits; the daemon decides
  acceptance.
- **A running verification hook is not an unexamined agent** — the old problem is
  gone because the daemon runs it itself and knows it is running; a settle budget
  (~30s) only
  prevents acting on a brief idle blip.
- **Retries are bounded and in-memory.** A failing verification hook injects the
  failure back up
  to `retryCap`, tracked in the daemon's memory. A restart resets the counter — the
  task still reaches `needs-review` correctly because that status is derived.
- **A fingerprint guards against re-injecting into a stuck agent.** If the worktree
  is unchanged for the stall budget after a failure, the task is `needs-review`
  (`stalled`): the agent was told what to fix and changed nothing.
- **Server death is handled by the worktree, not a special case.** Restart the
  server; tasks settle and their state decides. This is weaker than the old
  "escalate on server death" rule, but the old rule depended on stored verdicts that
  no longer exist — and the verification is the daemon's own run, so a merged
  branch is
  verified work.
- **Alerts dedupe by request id in memory.** One turn can raise several permission
  requests; alerting on "is /permission non-empty" fires repeatedly for one decision.
- **`needs-review` carries a reason in the log.** `retries-exhausted`, `stalled`,
  `worktree-gone`, `verify-failed` are recorded in the daemon's journal; `task list`
  re-derives the state from the worktree.
- **Actions carry their project** (the common-dir), because one daemon supervises
  every project and task names are unique only within one.
- **"Busy" is the session status, the child sessions, and live background workers.**
  opencode's `GET /api/session/active` reports `running` for the whole agent loop
  (LLM turns and long-running tool calls) and omits idle sessions, and it covers
  child sessions too; `observe.look_task` checks every session in the worktree, not
  just the parent, so a background sub-agent keeps the task running after the parent
  idles. A backgrounded shell or PTY is the second gap: the tool call returns, the
  session idles, and the process keeps running. `GET /api/shell` and `GET /api/pty`
  name the running worker (and the shell's `metadata.sessionID` ties it back to the
  turn), so a task is busy while either is live for its worktree. A pending
  `/api/permission/request` or a form for the worktree is `blocked`. Dispatch no
  longer spawns an `opencode run` process, so there is no process-based signal to
  hold settling on — the session state, the live workers, the worktree state and the
  verification hook are the truth. Blocked asks stay pending until a human
  answers them: the headless `opencode run` loop used to auto-reject (or
  auto-approve with `--auto`) every ask before a human could see it.
- **Teardown stops the location's workers before removing its worktree.** The only
  remaining process to kill is a legacy dispatch, but shells and PTYs are owned by
  the shared service, not orch. `merge._remove_worktree_and_branch` and
  `reset_task` delete the location's running shells/PTYs first, so a backgrounded
  ingest cannot survive with a deleted cwd (the class of orphan this fixed). The
  service and its sessions are left alone.
- **A user interrupt and an orphaned ask are derived from the session record,
  never stored.** V2 records the turn's `outcome` on the session
  (`succeeded`/`failed`/`interrupted`) and on its trailing idle message, so a
  stopped turn is read directly; `observe.look_task` also cross-checks the last
  assistant message's error. When a turn is stopped in the TUI
  (`POST /api/session/{id}/interrupt`), opencode does **not** garbage-collect the
  permission ask that turn created — so an idle session can carry a pending ask
  forever, and a scan that treats "a pending ask exists" as `blocked` would
  freeze the task for good. A pending ask whose **owning message**
  (`source.messageID`) was aborted is **orphaned** (never a live block, and the
  daemon replies `reject` to clear it). An interrupted task with work (`dirty` or
  `diff`) is held as `needs-review` (`interrupted`) — the human stopped the turn
  and must verify it, so it is never auto-merged or auto-committed; an
  interrupted task with no produced work has a branch tip still at base's tip, so
  the empty-branch hold below catches it too. Only live asks
  (owning message not aborted) keep the `blocked` alert flow.
- **The scheduler is on by default for new projects made by `init`/`create`.** `orch
  init` and `orch project create` write `scheduler.enabled: true` (with
  `maxConcurrent: 1`) into `.orchestration/config.json`, so those projects start
  auto-dispatching; the daemon fills free `maxConcurrent` slots with the next unclaimed
  declared task. `orch project clone` scaffolds with it **off** (a cloned repo is not
  ours to auto-start), and any project opts out with `orch project scheduler off`. The
  scheduler never dispatches a task whose front matter says `wait_human_start: true`.
  The
  policy is read from the **committed copy on the base branch** — the same authority
  rule as the verification hook — so an uncommitted edit (`orch project scheduler <n>` writes the
  working-tree copy for review) never takes effect silently, and the policy is never
  whatever `.orchestration` directory discovery happened to find first. Beyond the
  per-project cap, a **machine-wide budget** (`orch daemon budget`, stored in
  `~/.config/orch/daemon.json`) caps the scheduler's total in-flight task agents
  across all projects; like the per-project cap it bounds auto-dispatch only, never
  a human's `orch task start`.
- **The machine runs and merges by default; the human opts in per task.** Two
  front-matter flags, both default false: `wait_human_start: true` keeps the
  scheduler from auto-dispatching a task until a human runs `orch task start`;
  `wait_human_merge: true` verifies and commits a task but leaves it ready for
  `orch task merge <name>` instead of auto-merging. This decomposes the earlier
  `hitl` flag (which meant "a human starts it" and also "a human resolves its
  conflicts") into one flag per human checkpoint. Both flags are read from the
  committed copy on base — the same authority rule as the verification hook — so
  neither an agent nor an uncommitted edit can grant or revoke them.
- **The phone notify is the consumer's job, not orch's.** The daemon's `alert`
  action only logs that a human is needed (deduped by request id); `orch task list
  --status all` renders blocked sessions and `needs-review` from the scan. orch has
  zero phone knowledge. The add-on (`~/stuff/phone-approval`) integrates with orch
  by polling `orch task list --status all --json` or tailing the journal — the
  coupling points the right way, so adding a notifier costs orch nothing.
- **The scheduler conditions dispatch on `dependencies:` front matter.** A declared `todo` task
  dispatches only when every dependency slug is **archived** — or was never declared,
  because a slug that never existed cannot block. An open declared task with the same
  name always holds its dependents, even one `reset` back to `todo`. The frontier is
  exactly the all-dependencies-archived set, so the map of what is grabbable is
  derived, never stored.
- **Task references are slugs that render as links.** The body-level
  `- **Dependencies:** none` line is gone; blocking lives in the front matter as
  `dependencies: [<slug>, ...]`, where a slug is the sibling `tasks/<slug>/` name.
  The scheduler parses slugs (never links); a link is only how a task renders a
  reference to another task.
- **A dependency typo is a permanently blocked task, and `doctor` says so.** A slug
  that is neither declared nor archived can never satisfy the dependency check, so
  `check_task_dependencies` fails loudly on it.
- **The human answers a block through the CLI, not through orch's memory.**
  `orch task answer <name> allow|deny` (or a question's text) posts the reply to the
  shared opencode service for the pending request the scan already surfaced. In V2
  a permission reply is session-scoped:
  `POST /api/session/{sessionID}/permission/{requestID}/reply` with
  `{decision: once|reject, message}` (allow maps to `once`, deny to `reject`, and a
  deny can explain itself in `message`). A V2 question is a **form**:
  `POST /api/session/{sessionID}/form/{formID}/reply` with `{answer: {field: value}}`.
  It is a human act against the live service, not stored state; the daemon notices
  the unblock on its next scan.

## `cron.py`

- **Cron runs inside the one daemon, not system cron.** The supervisor already wakes
  every second and reads each project's **committed** `.orchestration/config.json`, so
  a scheduled job needs no per-job systemd unit, no second scheduler, and no extra
  trust decision: it inherits the daemon's trust-bound project set. A project adds a
  job by committing one object.
- **The config key is `cron.jobs`.** It was briefly `cron.sessions`; the reader still
  accepts that alias and every write migrates the block to `jobs`. A job is the thing
  declared in config; the opencode session it opens is still a session.
- **Only `name`, `schedule` and `prompt` are required.** `promptFile` is the alternative
  to inline markdown (read from the committed copy first, then the working tree).
  `model` and `agent` are optional and ride through to `POST /api/session`; orch does
  not choose a model.
- **Editing is one code path.** `orch cron list|add|update|remove` and the
  `list_jobs`/`add_job`/`update_job`/`remove_job` custom tools share the same Python
  edits (the tools are another `orch tasktool` op), so the CLI and an agent cannot
  disagree about validation or messages. Both write the **base worktree's** config and
  commit it by default, because the daemon only reads the committed copy.
- **Never sweep up someone else's edit.** If `.orchestration/config.json` was already
  dirty before the command, the change is written but not committed; the message says
  so. A cron command must not fold a human's in-progress `verify` change into an orch
  commit.
- **Due is a crossing, not an equality.** Each tick compares the schedule against the
  last time the job was *checked*. A restart or a slow verification pass that hides the
  exact minute still sees the occurrence it crossed. A brand-new job starts with a
  one-minute window, so declaring a daily 09:00 job at 15:00 does not replay this
  morning; a daemon that was down at 09:00 fires once on restart.
- **The session title is the record.** Titles are
  `orch:cron:<name>:<epoch>`, so a restart, a duplicated tick, or a lost state file
  cannot replay a slot. `~/.local/state/orch/cron.json` only holds `last_check` (so a
  crossing can be found) and is written at most once a minute; it is a hint, never a
  verdict.
- **A cron job is not a task.** Its session opens on the base worktree, queues the
  prompt as its first turn, and is never verified, merged, or archived. Its work stays
  for a human or a follow-up task. A still-running previous run is skipped by default
  (`"overlap": "allow"` opts into stacking).
- **A bad entry is reported once and skipped.** One typo must not take the reconcile
  loop — and therefore every task in every project — down with it.

## `dispatch.py`

- **Claim is `git worktree add -b`.** The refusal to double-claim is the branch
  already existing — checked even in dry-run, so a dry-run cannot mislead.
- **Order is the design.** Refuse an existing claim → `pre-task-create` from the
  dispatcher's worktree → create the worktree → `post-task-create` from the new one →
  note whether a verification hook is committed → dispatch.
- **Dispatch is a server-side session, not a spawned process.** `POST /api/session` (with `location.directory`)
  binds the session to the task worktree (the workspace-routing middleware honours the
  query), then `POST /api/session/{id}/prompt` sends the task prompt. Nothing is
  forked, so a Ctrl-C meant for the CLI cannot touch the agent, and there is nothing to
  detach or kill at teardown. The trade that buys the permission gate: the headless
  `opencode run` loop that used to auto-answer every ask is gone, so asks stay pending
  until a human answers them.
- **Completion is never the dispatch call's return.** The agent declares done by
  committing its work; the daemon then derives completion from the git state (clean +
  committed + diffing) once the session idles.
- **Task agents commit with the machine's existing git identity.** Per-worktree
  identity was tried and rejected: it needs `extensions.worktreeConfig`, and enabling it
  in the shared config breaks every existing linked worktree of a bare-repo project
  (the `project create` layout) that lacks a `config.worktree` file — git then refuses
  `git status` in the base worktree with "must be run in a work tree". So nothing is
  configured at dispatch; the agent commits with whatever identity exists (global or
  repo-local), exactly like the merge-resolution agent, and the verification hook's
  pass-commit still uses the explicit `-c user.name=orch` identity.

## `verify.py`

- **The hook that runs is the one committed on the base branch, never the
  working-tree copy** — because a dispatched agent was once observed rewriting its
  own verification hook and being reported `passed`. An agent that can edit its own
  verification hook can always pass it.
- **The staged hook copy lives outside the worktree**, so it is neither
  fingerprinted
  nor visible to `git status`.
- **NO_VERIFY is the implicit unverified state, not a failure.** Verification is
  opt-in per project: committing the `session-idle` hook turns it on; its absence
  means the daemon accepts the work without verification. There is deliberately no
  switch to turn verification off — the presence or absence of the hook is the whole
  statement. A present hook that fails still never passes; only a present-and-passing
  (or absent-and-implicitly-accepted) task reaches done.
- **A hanging verification hook fails, never "unknown".** Inconclusive-therefore-fine is how a
  wedged suite starts passing work.
- **`DIVERGED` does not disqualify.** The committed copy is what ran, so its verdict
  is sound; it is flagged because an agent editing its own verification hook is
  worth a human's
  attention.
- **The router is gone.** There is no plugin contract, no plugin freshness check, no
  per-directory import caching to keep in sync — the daemon runs every
  verification hook. Deleting
  the plugin deleted three whole classes of staleness problem.

## `init.py`

- **The scaffolded verification hook is fail-closed** and documents the contract:
  on pass it
  commits the work (idempotently); on failure the output is fed back by the daemon.
  `orch init` installs it machine-level as `~/.config/orch/hooks/session-idle.example`,
  inert until the project copies it to `hooks/session-idle`, makes it executable, and
  commits it — the same opt-in contract as the lifecycle hooks.
- **A bare target is refused, not silently written beside.** Hook definitions must
  live inside a worktree and be tracked.
- **Templates are never hooks.** `orch init` writes every template as an inert
  `*.example` in `~/.config/orch/hooks/`, and scaffolds the project-relevant set
  (session-idle, the lifecycle hooks, and one per opencode server event — never the
  machine-level notification hooks) into a project's `.orchestration/hooks/` as the
  same inert, gitignored, non-executable references, so the hook directory matches
  the global one. `.gitignore` rules (`*.sample`, `*.example`) keep the copies
  untracked. A project has no verification hook at all until it copies a template
  to the real name,
  makes it executable, and commits it. Nothing is overwritten without `--force`.
- **Every opencode event gets a hook, and the daemon fires it from the SSE stream.**
  `orch init` installs one template per event type (machine-level `.example`),
  dots mapped to dashes, from `src/orch/opencode_events.py` — the
  single source of truth for the vocabulary, replacing `docs/events-raw.tsv`;
  with nothing left to mirror there is no drift test. All templates come from one
  source (`hooks.event_hook_template` for events, `SESSION_IDLE_TEMPLATE` for the
  verification hook, `TASK_HOOK_TEMPLATE` for the lifecycle hooks), so the copies
  cannot drift either. The daemon's `EventWatcher` thread reads the shared
  server's `GET /api/event` stream and fires a copied, executable hook per event,
  with the event JSON on stdin; a session-scoped event routes to the project
  whose worktree owns the session. Hooks are fire-and-forget: a slow hook never
  blocks the stream, and a non-zero exit only lands in the log. One reservation,
  not an omission: `session.idle` is the verification hook's name, so its template is
  the verification one (there is no separate event template for it) — and the consumer
  never fires the verification hook
  from the stream, because the daemon already runs it on settle.
- **The stream is a trigger, not a truth source.** The SSE consumer fires hooks;
  it never decides task state. Task status still comes from git + `/proc` + the
  server's REST endpoints, so a missed event or a dropped connection degrades to
  "no notification", never to a wrong verdict. Reconnection is automatic and the
  poll loop is the source of authority.

## `merge.py`

- **Only a clean, committed branch merges.** The agent is expected to commit its work as
  the declaration of done; the old "commit uncommitted work before merging" step is gone,
  and the daemon never auto-commits a dirty branch as a shortcut past its own
  verification — the verification hook's pass-commit (and the no-hook implicit acceptance)
  are the only commits that stand in for a verification the daemon performed.
- **The archive is `git mv tasks/<name>/task.md archive/<name>/task.md` + a commit.**
  The spec survives, the merge commit is the log, and the active `tasks/` tree stays
  light. `git mv` needs the destination directory to exist first.
- **The merge is `--no-ff` and a conflict is left in progress, never silently retried.**
  On conflict the daemon does not abort: `MERGE_HEAD` stays, the scan derives the task
  as `needs-review (merge-conflict)`, and the daemon backs off instead of re-running
  the merge every cycle. **Resolution follows `wait_human_start`**: a human resolves
  a human-started task in the base worktree; a machine-started task gets an agent
  dispatched into the
  base worktree to resolve and commit, bounded by `retryCap` before it escalates to a
  human. Either way, once the merge lands the branch's commits are contained in base.
  A contained branch that **produced work since its claim** is finalized rather than
  held: there is nothing to merge, so the cleanup hooks run, the worktree and branch are
  removed, and the spec is archived. The claim's starting commit is recorded in
  `refs/orch/claims/<branch>` at dispatch (older claims fall back to the branch reflog),
  so a contained branch that committed nothing is still distinguishable and stays a
  `needs-review` hold for a human. The
  failed-merge backoff is honoured like every other held case, so the hold is not
  re-emitted on every tick. The resolution agent
  is detected by base-worktree path **and** task title, because the base worktree is
  shared with every task. `task merge`
  still re-runs a merge after a human has aborted or fixed one.
- **A rewritten base re-anchors the branch; it is never replayed as task work.** A
  force-push (or a `pull --rebase` of already-published commits) orphans every task
  branch's fork point. The branch then carries a patch-identical copy of base's own
  commits; a three-way merge against the old merge base turns one real commit into
  dozens of conflicted files, and the conflict set hides which hunks are the task's.
  The catch-up reads the old fork point from base's reflog (`merge-base --fork-point`,
  falling back to the merge base) and rebases with `--no-reapply-cherry-picks`, so only
  the commits the task produced are replayed. Its steps name the rewrite and the number
  of dropped duplicates, so a resolving agent knows the remaining conflicts are its own
  work. This is a recovery path, not a licence to rewrite a base: it cannot remove the
  semantic conflicts a rewrite creates.
- **`remove_task` and `reset_task` force-delete the branch** — they are explicit
  removal acts (a verified diff-less task, or a human decided to discard). Only
  `merge_and_cleanup` uses `-d`, preserving "a `-d` refusal means real unmerged work".

## `tasks.py`

- **`task add` writes only the spec.** No TASKS.md is created, appended to, or
  generated. The backlog is `tasks/*/task.md` on base; the CLI renders it.
- **An existing spec is never overwritten** — it is hand-written prose nothing can
  regenerate.
- **Being off base is warned about, not silently redirected** — a task committed on a
  feature branch is not dispatchable, and hiding that would be a silent surprise.
- **Names go through `slug`** so the directory and the branch cannot disagree about
  what the task is called.
- **`task draft` is gone; intake is an opencode conversation over a plugin.**
  The one-shot CLI draft (`opencode run --attach` writing specs from a hardcoded
  prompt) is replaced by four machine-global opencode custom tools —
  `create_task`, `update_task`, `archive_task`, `delete_task` — registered by one
  orch-owned **plugin** (`tools/orch.ts`, installed by orch into
  `~/.config/opencode/plugins/`; OpenCode 2 has no `tools/` directory). The plugin
  registers each tool through `ctx.tool.transform` with a JSON-Schema input, so
  headless sessions and any local TUI get them. The tools are thin bridges to a
  Python backend (`orch tasktool` — a hidden dispatcher subcommand) — the plugin
  spawns it and pipes the args as JSON — so slugs, front matter, dependencies and
  refusals share orch's code.
  **The tools commit their change to the base branch by default.** The
  human-in-the-loop gates are the wait flags — `wait_human_start` (a human starts
  the task) and `wait_human_merge` (a human merges verified work) — exactly like
  the daemon's automatic merge. A task with `wait_human_start: true` stays an
  uncommitted draft the human reviews before it is committed; a task with no human
  gate is committed on the spot so the daemon can dispatch it and the loop runs on
  its own. `commit: false` (or `commit: true` to override a wait gate) opts out.
  The tools never claim or dispatch a task, and they never trust a project.
  **A new local plugin only loads at service startup**, so `orch install` restarts
  the shared service after writing it (a hot reload of a newly added file does not
  pick it up).
- **The wait flags are decided in the conversation, never hardcoded.** The old
  prompt baked in `wait_human_start: true` for the spec task and `false` for the
  slices. `create_task` takes `wait_human_start`/`wait_human_merge` as optional
  booleans that the agent passes as the human's preferences surfaced in the
  conversation — they default to `false` (scheduler-eligible, auto-merge) when
  not passed. The tool validates their type, but the decision is the
  conversation's, not the tool's.
- **The decomposition teaching lives in the tool description, not a skill.** The
  spec-and-slices workflow (a spec task anchoring one or more vertical slice tasks,
  `dependencies:` blocking edges, expand-contract for wide refactors,
  behavior-over-procedure, runnable Verifications) is carried by `create_task`'s
  own description. A skill was considered and dropped: it only fires if a model
  decides to load it, and it would be a second source of truth that can drift from
  the tools. The tool is always present, so its description is the single contract.
- **Agent control is bounded by the tool, not by config.** Because the tools are
  machine-global, they are callable from any opencode session, so a per-project
  config gate would be theater. The safety invariants live in the tool itself:
  refuse outside a project, resolve the base (primary) worktree so a spec written
  from any worktree lands and commits on the base branch, refuse a claimed task,
  refuse `delete_task` while any open declared task depends on it.

## `agent.py`

- **One primary agent per project, found live, never stored.** It is the session
  titled `orch:agent` in the project's base worktree on the shared opencode
  service; the first `orch attach` creates it via `POST /api/session` (with
  `location.directory`), and every later conversation continues the same session
  through opencode's own TUI. No
  registry, no file — the "repo is the state" rule holds for a conversation too.
- **`orch ask` was removed; `orch attach` replaced it, because a second client was
  more inconvenient than useful.** The headless ask surface — a blocking reply, a
  *thinking* spinner, `--stream`, `--async`, `--compact`, `--status` — duplicated a
  tool the human already has: opencode's interactive TUI. Every feature was a shim
  that had to keep up with opencode's own conversation UI (streaming parts, thinking,
  tool traces, compaction, permission handling), which is a treadmill: the moment
  opencode's UI improves, the shim drifts. Managing the conversation through the TUI
  is simpler because there is nothing to maintain — orch only resolves the project's
  server and session, and opencode owns the conversation. `orch attach` is therefore
  a **thin resolver, not a client**: it finds or creates the session id and `exec`s
  `opencode <base> --session <id>` (V2 has no `attach` subcommand; the TUI discovers
  the shared service and its auth itself), so the interactive TUI owns
  the terminal and conversation features stay opencode's. The one thing the headless
  client *did* provide — sending a message without opening the TUI (`--async`) — was
  kept reachable through the same session from any opencode client, and answering
  blocked permission asks stays a first-class `orch permissions` surface.
- **The primary agent is outside the daemon's loop.** It works in the base worktree
  (the human's checkout), its edits stay uncommitted for the human to review, and it
  is never verified, merged, or torn down. Task worktrees branch from base HEAD, so its
  uncommitted edits never leak into a task.
- **The primary agent is a server session like any task agent — no run loop.**
  Creation is `POST /api/session` (with `location.directory`) with no prompt;
  nothing ever spawns `opencode run`. That means the primary agent is held to the
  same permission gate as task agents: an ask stays pending (surfaced as a
  `primary-agent@<base>` owner in `orch permissions` and shown live in the attached
  TUI) instead of being auto-rejected by a headless run loop. The session's
  `location.directory` binds it to the base worktree, so a neutral service cwd is
  no obstacle.

## `cli.py`

- **`orch permissions` is coverage, not policy.** An approval is still a one-time
  reply to one pending request — the interactive walk, the one-shot, and the list
  all hit the same `reply_permission`/`reply_question` endpoints and persist nothing.
  Persistent tiers of allow/deny rules (global / project / task) were considered and
  rejected: they would be a new state store the design has none of, and they would
  quietly make approval not-one-time. The "three levels" the walk offers are scopes —
  task, project, machine — not layers of policy.
- **Interactive by default; a flag is the non-interactive switch.** The TTY gate
  guards only the flagless default. `--task <name> allow|deny [--reason]` (one-shot),
  `-C <dir>` (list this project's asks), and `--json` all skip it, so the command
  never hangs in a script or a notification flow. `-C` alone means "list, don't
  prompt", which is why an interactive walk for a specific project must be run from
  inside that project.
- **A permission ask is described by what the agent is trying to run, not the
  permission glob.** The server's ask carries tool-specific `metadata`
  (`filepath`, `command`, `url`, …); rendering the glob made a denial unjudgeable
  ("external_directory: /tmp/*" vs "read /tmp/x.sh"). `observe._describe_permission`
  prefers the metadata target and falls back to the resource glob only when metadata
  carries nothing. The same text feeds the walk, the `--json`/`-C` lists, and the
  daemon's alert lines, so a human never decides on a glob.
- **A deny explains itself and keeps the agent working.** Rejecting a tool call ends
  the agent's turn; without a reason the model stops, the session idles, and the
  daemon holds the clean, unchanged task as `needs-review`. So a deny sends its reason both
  in the reply's `message` field (the rejected tool result tells the agent why) and
  as a `prompt` nudge to adjust and continue. A denial becomes a conversation —
  the agent responds, tries a different approach, and may raise a fresh ask for the
  human to decide again — instead of a dead end. The empty reason falls back to a
  generic denial so the flow never blocks on the human's typing.

## `harness.py`

- **All harness knowledge lives on the Python side, and it is V2.** The module is
  the one place that knows the wire contract: the `/api/*` paths, the `{data: …}`
  envelopes, and the service password. `prompt`
  (`POST /api/session/{id}/prompt`, `delivery: queue`) is the injection channel the
  daemon uses to retrigger an agent on a failed verification hook.
- **Every request is authenticated.** OpenCode 2 exposes an authenticated API: the
  service registers a password in `~/.local/state/opencode/service.json`, and every
  call carries HTTP Basic auth (user `opencode`, that password). `server.py`
  registers the password with `harness` when it discovers the service, so callers
  keep passing just a port.
- **`/api/permission/request` and `/api/form` are location-scoped.** Their query is
  an object, `location[directory]=<worktree>`, so every call must pass the worktree
  — an unscoped call silently reads as "nobody is blocked". A permission reply is
  session-scoped: `POST /api/session/{sessionID}/permission/{requestID}/reply` with
  `{decision: once|always|reject}`; a V2 question (a **form**) replies at
  `POST /api/session/{sessionID}/form/{formID}/reply` with `{answer: {field: value}}`.
- **The permission reply takes an optional `message`.** It is the rejection text the
  agent sees in its tool result, so a deny can explain itself in the agent's own
  context rather than only in the human's terminal. The explainable-denial flow in
  `cli.py` relies on it (alongside a `prompt` nudge to keep the session busy).
- **`GET /api/session` is global, not per-service** — the `?directory=` filter is
  the only usable join from a task to its state, and `GET /api/session/active` is
  the busy check.
- **`server.heartbeat` separates "stream alive, agent quiet" from "stream dead"** —
  the absence problem the daemon has to solve.

## `install.py`

- **The global install is a physical copy, not a symlink to a checkout.** A
  symlink-to-checkout was considered and rejected: moving or deleting the checkout
  leaves a dangling link and a generic `no such file or directory` error. Instead
  `orch install` copies the entire repo tree minus `.git` to exactly one canonical
  path — `$XDG_DATA_HOME/orch`, default `~/.local/share/orch` — so the copy is a
  static, `.git`-free snapshot. `server.orch_bin()` and `custom_tools._tool_bin()`
  resolve the installed copy's own `bin/orch` by walking up from `__file__`, which
  is why the copy preserves the `bin/` + `src/` sibling layout.
- **The baked `ORCH_BIN` is decoupled from the running tree.** A `__file__`-relative
  walk only agrees across processes when they all run the same copy; a long-lived
  daemon started from a checkout keeps old code while the CLI runs the installed
  copy, so each bakes a different path into the custom tools and `orch doctor` flips
  stale forever. Both resolvers prefer `install_dir()/bin/orch` (via
  `install.canonical_bin()`) whenever an install exists, falling back to the running
  tree only when uninstalled — so the config is identical no matter who wrote it.
- **A daemon started from a checkout re-execs onto the install.** `daemon run`
  compares its own source tree against the canonical install and, on drift,
  `os.execv`s the installed binary. It never fires for a dev running the checkout
  with no install present.
- **`orch install` and `orch daemon restart` bounce the daemon.** `systemctl enable
  --now` never restarts a running unit, so a fresh `ExecStart` was ignored by the
  live supervisor. `daemon.install()` now restarts after enabling, and `orch daemon
  restart` is a first-class subcommand, so new code always takes effect.
- **There is exactly one canonical path, and the launcher is a real file.** `orch`
  resolves on `PATH` through `~/.local/bin/orch`, a non-symlink file that imports
  `orch.cli.main` from the installed `src` (recomputing the canonical dir from
  `XDG_DATA_HOME` at runtime, like `install_dir()` does). `orch update` takes no
  path argument because there is only one canonical path; update later fetches the
  canonical repo into a temp dir and swaps the verified tree in (clone-to-temp +
  swap), which is why update never needs `.git` inside the install.
- **Install is idempotent and reports `created` / `updated` / `already current`.**
  A tree manifest (relative path → content hash, excluding `.git`) decides whether
  the copy is current; the launcher is compared byte-for-byte. A non-orch file
  already sitting at `~/.local/bin/orch` is never clobbered — install refuses and
  exits non-zero so the owner can decide.
- **`orch uninstall` removes only the launcher and the canonical install dir.** It
  never writes, modifies, or deletes anything inside any project's `.orchestration/`
  — that belongs to the project. The repo-local `bin/orch` stays usable for
  development: the checkout does not require the install and the install does not
  require the checkout.

## `server.py`

- **orch does not run its own server any more; it uses opencode's.** OpenCode 2
  manages one background service per machine (`opencode serve --service`),
  registering its URL and password in `~/.local/state/opencode/service.json`. orch
  discovers that service, authenticates to it, and only starts
  `opencode serve --service` itself when none is running. This is the V2-native
  version of "one server per machine": there is no orch-owned `opencode serve`, no
  `server.json`, and no log parsing for a port.
- **The service is shared with the user's own opencode clients, so orch does not
  stop it.** `orch uninstall` and the daemon leave it running; only an explicit
  `orch server stop`/`restart` touches it. The daemon restarts it when it is dead or
  unresponsive (`opencode service restart` semantics).
- **A changed custom-tool plugin forces a restart.** OpenCode loads a *newly added*
  local plugin only at service startup, so `orch install` restarts the service after
  writing `orch.ts`; otherwise the task tools would be invisible to sessions.
- **The service starts in a neutral directory** that is not a project, so its own
  config never becomes the ambient default for dispatched work.

## `doctor.py`

- **Every check exists because its failure mode is invisible.** Loud verification is
  the only defence.
- **No daemon is a FAIL, not a note** — everything appears to work until you ask for
  a result.
- **Staleness is a start-time comparison.** `doctor` reads the running supervisor's
  elapsed time (`ps -o etimes`) and fails if any source file is newer — a long-lived
  process holds what it imported at startup.
- **Linger is checked**, because it is easy to miss and silently defeats the point.

## `project.py`

- **Projects track origin by default.** `create`, `clone`, and `base` configure the
  fetch refspec (`+refs/heads/*:refs/remotes/origin/*`), fetch origin, and point the
  base branch at its upstream, so the base and any branch pushed with `-u` from a
  worktree is remotely tracked. The fetch is a hard requirement: a project with an
  origin that cannot be fetched fails setup, because an untracked remote silently
  rotted into the unknown-sync marker and per-worktree pushes had nothing to compare
  against. A project with no origin is left untracked, not failed. The daemon loop
  still never fetches; refresh is a manual `git fetch`.
- **A default `git pull` may only fast-forward the base.** Tracking also pins
  `pull.ff=only`. The base is what every task branch is cut from and merged into, so
  a pull that rebases it rewrites published commits and orphans every live task
  branch in one step. A divergent pull now aborts and asks the human to choose; an
  explicit `git pull --rebase` still works when that is really what they mean. This
  is the prevention counterpart to the catch-up re-anchor in `merge.py`.

## Removed with the store and the router

- **Leases are gone.** "Definitely dead" no longer needs a lease; the settle budget
  and the worktree state replace it.
- **Verdicts are gone.** The daemon's log is the record; the merge commit is the
  verdict. A verdict a plugin reported from inside the agent's server was a
  self-report, and the agent's bash tool could forge any of it — deleting the plugin
  deleted the channel.
- **`harness_seen` history is gone.** `doctor` reads the live version against the
  floor; the dated history was a nice-to-have that required a store.
- **The `- [-]` TASKS.md write-back is gone** — there is no TASKS.md, and the branch
  is the rendered convenience now.
