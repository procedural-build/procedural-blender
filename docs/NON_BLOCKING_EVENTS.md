# Non-blocking jobs in the Procedural Compute Blender add-on

> Status: **implemented** (phases 0-5). The runner lives in
> `procedural_compute/core/jobs/` (`job`, `runner`, `main_queue`,
> `settings`, `transfer`, `capabilities`), the CFD scripts and plans in
> `procedural_compute/cfd/jobs.py`, and the thread-local request user in
> `procedural_compute/core/utils/compute/context.py`. Phase 6 (the MCP
> adapter) is not implemented; the add-on has no listener of its own.
>
> Scope: `procedural-blender` only. It does not change the gateway, the
> runner, or the case schema.
>
> Companion: `compute-runner/docs/BLENDER_MCP.md`. That document plans an
> AI/MCP bridge that reuses the official MCP-for-Blender add-on as a
> transport. This document plans how the add-on *itself* executes long
> jobs. The two are complementary: if the bridge is built later, it
> should call the job runner described here instead of growing a second
> execution path.

---

## 0. Summary and decisions

The add-on currently performs the gateway calls for a model run, and
every wait for that run, inside a Blender operator, i.e. on the main
thread. A wind-tunnel or wind-threshold run can take minutes or hours,
and `wait_until_finished()` sleeps in a `while` loop, so Blender's UI is
frozen for the whole run. Blender cannot be closed normally while the
main thread is inside that loop; the process has to be killed.

The fix is not a new product surface. It is a small, local job runner:

1. **An operator validates and snapshots everything it needs from `bpy`,
   then submits a job and returns immediately.** It never waits.
2. **A background "control" thread orchestrates every gateway call**
   (submit, configure, upload, download, list, delete, poll). It is pure
   Python and HTTP and never touches `bpy`; a small bounded pool does the
   blocking transfers, so many files move at once without one thread per
   file or a frozen UI.
3. **A single `bpy.app.timers` callback drains a thread-safe queue and
   applies results on the main thread** (store task ids, update panels,
   load probe meshes). It never blocks and never performs network I/O.
4. **Jobs are generator scripts that yield `Wait(seconds)`** instead of
   sleeping. A long server poll therefore parks the job without holding a
   thread, and cancellation is checked on every wake-up.

The official MCP-for-Blender add-on is **not** a substitute for this. Its
socket listener and command queue are a *request ingress*: commands arrive
on daemon threads and are executed **synchronously on the main thread** by
a timer pump (`addon.py`, `_drain_command_queue` → `execute_command`).
That makes waiting for a command non-blocking, not long operations. A
long command sent over that socket still freezes Blender. Reusing it would
add a GPL-3.0 dependency, a second installation step, and a remote-code
security surface without removing a single `time.sleep()` from our path.

**Decision: roll our own runner, and borrow the MCP add-on's proven
threading pattern, not its code.** If the AI bridge in
`compute-runner/docs/BLENDER_MCP.md` is built, keep the MCP add-on as the
external transport and make its operation registry call
`procedural_compute.core.jobs.submit(...)`; never vendor or import the
GPL add-on into this one.

The work also needs a few supporting changes that are easy to miss:

- snapshot scene settings into a plain object before leaving the main
  thread (the worker cannot read `bpy.context.scene`);
- give each job its own clone of `User` (the worker cannot call
  `sync_user()`, and token refresh mutates shared state);
- put finite timeouts on every `urllib` request (today `User._send` calls
  `urlopen()` with no timeout, so a stalled connection hangs a worker
  forever);
- split "prepare in Blender" from "upload over HTTP" — today the `upload`
  callback passed to `launch_task()` does both in one function;
- replace the blocking `wait_for_task()` calls with awaited job steps, and
  re-attach to a running task after a file load;
- route **every** gateway request through the same mechanism, including
  bulk uploads, bulk deletes, listings and downloads, because those block
  the UI longest on a large case (§4.7);
- use the gateway's bulk endpoints and archive upload instead of one
  request per file, which is the difference between minutes and seconds
  on a large case (§4.7.7, `compute-api-gateway-serverless/docs/BULK_FILE_OPS.md`).

Everything else is migration.

---

## 1. The problem

### 1.1 What a button press does today

Every run button in the CFD panel is wired to the same string-dispatch
operator (`cfd/properties/scene/control.py:120`):

```
panel button
  → bpy.ops.scene.compute_operators_cfd(command="run_wind_tunnel")
  → SCENE_OT_cfdOperators.invoke()          cfd/operators/compute.py:217
  → execute()                               cfd/operators/compute.py:209
  → run_wind_tunnel()                       cfd/operators/compute.py:385
  → launch_cfd_task()                       cfd/operators/compute.py:192
  → launch_task()                           core/utils/compute/view.py:439
      → ensure_project()                    HTTP: list/create project
      → reusable_task() / get_task()        HTTP: read the stored task
      → requeue_when_finished()             core/utils/compute/view.py:327
          → wait_until_finished()           core/utils/compute/view.py:293
              while not terminal:
                  time.sleep(2)             core/utils/compute/view.py:312
      → submit_task() / post_task_config()  HTTP
      → upload()                            bpy STL export + HTTP PUT
      → files_ready()                       HTTP
```

`execute()` is called from `invoke()` on the main thread. Every item in
that chain therefore runs on the main thread, including:

| Blocking point | File | Why it blocks |
| --- | --- | --- |
| Waiting for a previous run of the same task | `core/utils/compute/view.py:293-325` | `time.sleep(2)` in a `while` loop, up to 6 hours |
| `probe_selected` after submitting | `cfd/operators/compute.py:688` | `wait_for_task(task)` |
| Uploading geometry | `cfd/operators/compute.py:251-298` | STL export plus one HTTP `PUT` per object: N sequential requests for N surfaces |
| Uploading an EPW | `cfd/operators/compute.py:444-455` | file read plus one HTTP PUT |
| Loading probe results | `cfd/operators/compute.py:780-816` | lists the whole task tree, then downloads and applies one file at a time |
| Loading result matrices | `cfd/operators/compute.py:838-859` | lists the tree synchronously; downloads use the fragile `AsyncLoop` |
| Cleaning a task | `cfd/operators/compute.py:861-889` | one `GET` per directory, then one `DELETE` per file, with `time.sleep(0.02)` between deletes at line 560 |

A Virtual Wind Tunnel run is the worst case for the wait, because it is
measured in hours, not seconds. Bulk file work is the worst case for
request count: a case with 800 surfaces is at least 800 sequential `PUT`s,
and cleaning it is another 800 sequential `DELETE`s after a recursive
listing. Neither is a single slow request; both are thousands of
round trips that hold the main thread. The 6-hour default timeout in
`wait_until_finished()` exists precisely because these runs are long; the
result is a Blender window that is unresponsive for up to six hours.

### 1.2 What "non-blocking" must mean here

Requirements for this change:

| # | Requirement |
| --- | --- |
| R1 | Pressing a run button returns control to Blender in well under a second. |
| R2 | Panning, editing, saving and closing Blender keep working while a job runs. |
| R3 | Closing Blender does **not** cancel the server-side run. Re-opening the file must show what happened. |
| R4 | No `bpy` data or operator is touched outside the main thread. |
| R5 | One button press submits one task. A retry or a double click must not create two billed runs. |
| R6 | Cancel stops the add-on following the run; optionally it also calls the gateway's cancel endpoint. |
| R7 | Errors are surfaced in the panel and the log with enough context to act on them. |
| R8 | The runner is testable without a Blender GUI. |
| R9 | No new mandatory third-party add-on or service is required to run a model. |
| R10 | Existing gateway call order and semantics are preserved: config → uploads → files-ready. |
| R11 | Every gateway request — submit, config, upload, download, listing, delete, login — runs on a worker; no operator or panel callback performs I/O (§4.7.1). |
| R12 | Bulk uploads and deletes show per-file progress, can be cancelled between files, retry transient failures, and do not re-send unchanged files. |
| R13 | File setup uses one request per batch where the gateway supports it (bulk delete, recursive listing, staged import, zip upload), falling back to per-file calls on older deployments. |

---

## 2. What the MCP-for-Blender add-on actually does

The facts below were read from the upstream source at commit
`7bb410676253997ff174edc08a460f7e49baeeea` (2026-12-08), add-on version
2.3, protocol version 19. That commit is **not pinned** by this document;
the numbers are here to make the comparison concrete.

### 2.1 Threading model

| Piece | Where | What it does |
| --- | --- | --- |
| `BlenderMCPServer.__init__` | `addon.py:1391` | Creates a `queue.Queue` for commands and holds one bound `_drain_timer` method |
| `start()` | `addon.py:1530-1565` | Binds a TCP socket, starts a daemon `_server_loop` thread, and registers the drain timer with `bpy.app.timers.register(..., persistent=True)` at line 1559 |
| `_server_loop` | `addon.py:1631` | Accepts clients in a daemon thread; one daemon handler thread per client |
| `_handle_client` | `addon.py:1729` | Parses newline-buffered JSON and calls `command_queue.put((command, client))` at line 1758. It never touches `bpy` |
| `_drain_command_queue` | `addon.py:1660-1699` | Runs on Blender's main thread; drains the queue with `get_nowait()`; calls `execute_command()`; sends the reply; returns `0.05` to be called again |
| `execute_command` | `addon.py:1782` | Executes the command **synchronously** and returns its result |

The important line is `response = self.execute_command(command)` at
`addon.py:1684`: the timer does not hand work to another thread. It runs
the operation on the main thread and only returns to Blender when the
operation finishes. The add-on's own source comments acknowledge this
("a long import or boolean", `addon.py:1675-1678`).

### 2.2 Consequences

- The MCP add-on solves *waiting for a request to arrive*. It does not
  solve *running a long request*.
- If we sent it `start a VWT run` and it called our current
  `launch_cfd_task()`, the main thread would block exactly as it does
  today, except now the user also has a socket client waiting.
- Sending it code that starts a background thread and returns would work,
  but then the job registry, progress, cancellation and result marshalling
  all live in *our* add-on anyway. The socket only adds a transport.
- It has no concept of a job id, progress, cancellation, a panel row, or
  "the file was reloaded while this was running".
- The upstream add-on is GPL-3.0-or-later (`addon.py` header and
  `LICENSE`), while this add-on carries the Procedural licence. Importing
  or vendoring upstream code into `procedural_compute` is a licensing
  problem. Running it as a separate add-on and speaking a documented
  protocol is a different question, but it is still a mandatory extra
  install.
- It exposes arbitrary Python execution over TCP, with an opt-in to bind
  off loopback. That is a large security surface to adopt just to avoid a
  UI freeze.

### 2.3 What already exists in this add-on

Two partial mechanisms exist and should not be extended as-is:

1. **`core/utils/threads.py`** — `queue_fun()` starts a wrapper daemon
   thread whose target `put_item()` starts *another* thread and
   immediately `join()`s it. The queue is being used as a concurrency
   semaphore (size 4 by default, `nproc` for the `rpict` queue), but
   every call still creates two threads, and there is no completion
   callback, no error propagation and no cancellation. It is safe only
   for pure Python / subprocess work with no `bpy` access. It is used by
   the Radiance operators to run external programs.
2. **`core/operators/aiotasks.py`** — an `AsyncLoop` modal operator
   (`aiotasks.py:195`) that drives an asyncio loop once per UI timer
   tick, with `fetch_async()` polling a module-level `RESPONSE_CACHE`
   keyed by URL (`aiotasks.py:130-192`). The callback runs on the main
   thread (correct), but there is no error path, no cancellation, no
   de-duplication, and the worker calls `User.request()` with the global
   `USER[0]` while the main thread may refresh the same token. It is a
   useful precedent for "don't block the UI", not a foundation for run
   orchestration.

Using both would leave three concurrency systems in one add-on. The plan
below replaces `AsyncLoop`'s use for result matrices and leaves
`threads.queue_fun()` for what it is good at (external subprocesses).

---

## 3. Options

### A. Roll our own job runner (recommended)

A generator-based scheduler on one control thread, plus a
`bpy.app.timers` pump on the main thread. No socket, no new dependency,
no GPL code. Roughly 300–400 lines including tests.

**Pros:** fits the existing add-on and its licence; no install step;
job state, progress and cancellation are first-class; works for local and
fleet runs; testable headlessly; can later be driven by the MCP bridge.

**Cons:** we own the code and its failure modes.

### B. Reuse the MCP add-on as listener *and* executor

Send "run this" operations over its socket and let it execute them.

**Pros:** no new listener; one place for "remote control".

**Cons:** it executes synchronously on the main thread, so it does not
solve the problem (§2.1); adds a GPL dependency and a second install;
adds remote Python execution; adds version skew; the job still has to be
managed somewhere. **Rejected.**

### C. Reuse the MCP add-on as transport only (hybrid)

Keep our job runner, and later expose `jobs.submit()`, `jobs.status()`
and `jobs.cancel()` as registry operations on the pinned MCP add-on.

**Pros:** the eventual AI bridge gets access to runs without a second
execution path; the add-on's own UI keeps working with no MCP installed.

**Cons:** only worth doing when the bridge work item actually starts.
This is the recommended long-term shape, not a prerequisite.

### D. Extend the existing `AsyncLoop` / asyncio mechanism

**Pros:** already present; downloads use it.

**Cons:** the per-tick `loop.stop()` / `loop.run_forever()` dance is
fragile, the cache is keyed by URL, and there is no cancellation or error
model. Extending it means rebuilding the same job registry around a more
complex primitive. **Rejected as the base**; replace its two call sites.

### E. Server push (websocket / SSE) instead of polling

**Pros:** fewer requests; instant status.

**Cons:** the gateway exposes polling today; adding a push channel is a
gateway project, not an add-on one. Polling with backoff is sufficient.

### Comparison

| Criterion | A: own runner | B: MCP executor | C: MCP transport | D: asyncio | E: server push |
| --- | --- | --- | --- | --- | --- |
| Removes main-thread wait | yes | no | yes (runner) | partly | yes |
| New dependency | none | GPL add-on | GPL add-on (optional) | none | gateway change |
| Job id / progress / cancel | built in | no | built in | no | needs work |
| Panel integration | natural | awkward | natural | awkward | natural |
| Headless tests | yes | no (needs socket + GUI) | yes | hard | needs gateway |
| Security surface | unchanged | +arbitrary Python over TCP | +TCP when enabled | unchanged | unchanged |
| Version skew risk | none | high (active upstream) | high | none | low |

**Recommendation: A now, C later if and when the bridge lands.** The MCP
add-on remains an external, optional transport; it must never own job
lifetime and must never be imported by `procedural_compute`.

To be precise about the two roles in the question:

- **As a socket listener**, it is reusable later (option C), because a
  listener is just an ingress and we would speak its documented protocol.
  It is not needed for the local button-driven workflow, and it is not
  worth making it a prerequisite.
- **As the event-loop handler**, it is not reusable. Its pump consumes
  *commands* and executes them synchronously; it has no way to receive
  "job 17 progressed" events from our worker threads except by making a
  TCP client of ourselves. We should copy the *pattern* instead: one
  persistent `bpy.app.timers` callback that owns all main-thread work,
  registered only from the main thread, draining a thread-safe queue with
  bounded work per tick, and never touched from a worker.

---

## 4. Design

### 4.1 Components

```
┌──────────────────────────── Blender main thread ───────────────────────────┐
│ Operator (button)                                                          │
│   prepare: read props, export geometry, snapshot settings                  │
│   jobs.submit(script, plan)  ── returns immediately ──┐                    │
│                                                       │                    │
│ Panel draw: jobs.snapshot()  (read-only, no I/O)      │                    │
│                                                       │                    │
│ bpy.app.timers pump (every 0.1 s while active)         │                    │
│   drain main_queue: apply task ids, load a result file, redraw            │
└───────────────────────────────────────────────────────┼────────────────────┘
                                                        │
                          thread-safe queues / condition│
                                                        ▼
┌──────────────────────────── control thread ───────────────────────────────┐
│ Runner: one job at a time; generator scripts                              │
│   next(script) until it yields Wait(seconds) or returns                   │
│   heapq of wake-up times (no sleeping thread per run)                     │
│   HTTP via a per-job User clone; no bpy, no secrets.sync_user            │
└───────────────────────────────────────────────────────────────────────────┘
```

There is exactly one control thread. Long waits do not occupy it: a job
that is waiting on a server run yields `Wait(seconds)` and is parked in a
heap. The thread wakes on the earliest deadline or when a new job is
submitted, and advances the due jobs one generator step each.

This is deliberately the same shape as the MCP add-on's queue/timer
pump, rotated: the MCP add-on queues *commands into* the main thread; we
queue *results into* the main thread and never let the main thread wait.

| MCP-for-Blender | Here | Difference |
| --- | --- | --- |
| Socket listener daemon thread | Control/scheduler thread | Our ingress is a button press, not TCP |
| `command_queue` | `_MAIN_QUEUE` (results) + wake-up heap (waits) | We move results *out* of the worker; the MCP add-on moves commands *in* |
| `bpy.app.timers` drain (`_drain_command_queue`) | `bpy.app.timers` pump (`_pump_tick`) | Same mechanism, bounded work per tick |
| `execute_command()` (synchronous, may block) | One generator step (must not block; waits yield) | This is the crucial difference |
| `return 0.05` from the drain | `return 0.1` / `0.5` / `None` | Timer interval reflects job activity |

### 4.2 Threading contract

| Context | May do | Must not do |
| --- | --- | --- |
| Operator / panel / timer callback (main thread) | `bpy`, `bpy.ops`, read/write scene props, `jobs.submit()`, drain `main_queue`, `tag_redraw()` | `time.sleep` in a loop, network calls with no timeout, wait on a worker |
| Control thread | gateway HTTP, filesystem reads, pure Python (`json`, `os`, `re`, `csv`), `logging` | any `bpy` access, `bpy.path.abspath`, `bpy.data.*`, `bpy.ops.*`, `secrets.sync_user()`, `bpy.app.timers.*` |
| Any worker | `queue.put`, `threading.Event`, `logging` | mutate scene props, create datablocks, touch `bpy.context` |

Consequences to encode in the code, not just this document:

- `secrets.sync_user(login=True)` reads the scene. It must run **on the
  main thread before the job starts**. The worker receives a `User`
  clone.
- `bpy.path.abspath()` (EPW paths, local work dir) runs in `prepare`.
- `domain_json()`, `snappy_json()`, `to_json()` and STL export run in
  `prepare`.
- Selected objects, mesh data and probe points are snapshotted into plain
  Python structures in `prepare`.
- Names, not object references, are used to resolve objects when results
  are applied, and the apply step runs on the main thread.

### 4.3 Job model and state machine

```python
class JobState(str, Enum):
    QUEUED    = "QUEUED"      # accepted, not started
    RUNNING   = "RUNNING"     # a step is executing on the control thread
    WAITING   = "WAITING"     # parked in the wake-up heap (server run, retry)
    APPLYING  = "APPLYING"    # network done, main-thread commits pending
    DONE      = "DONE"
    FAILED    = "FAILED"
    CANCELLED = "CANCELLED"
```

```
QUEUED ──► RUNNING ──► WAITING ──► RUNNING ──► APPLYING ──► DONE
              │            │            │
              └────────────┴────────────┴──► FAILED
              │
              └──► CANCELLED
```

A `Job` record holds only plain data plus synchronisation primitives:

```python
@dataclass
class Job:
    id: str                    # uuid4; also used in log lines
    kind: str                  # "cfd.run", "cfd.probe", "cfd.load_results", ...
    label: str                 # shown in the panel
    scene_file: str            # bpy.data.filepath at submit time
    scene_epoch: int           # bumped on load_post (see §4.10)
    task_id: str               # last known task id
    state: JobState
    phase: str                 # "uploading geometry", "waiting for task 12 min"
    detail: str                # last status text from the gateway
    progress_done: int         # items completed (files uploaded, deleted, ...)
    progress_total: int
    bytes_done: int
    bytes_total: int
    error: str                 # message for FAILED
    created_at: float
    updated_at: float
    cancel: threading.Event
    result: dict | None
    events: deque              # bounded ring buffer of (time, level, message)
```

Rules:

- Only the main thread creates a `Job` and calls `submit()`.
- Any thread may mutate `phase`/`detail`/`state`; all reads in the
  panel go through a lock and copy out a small snapshot.
- Terminal jobs stay in the registry for a configurable time (e.g.
  10 minutes) or until dismissed, so the panel can show the result.
- Starting a job with the same `dedupe_key` (by default
  `(kind, scene_epoch)`) **deduplicates**: return the active job instead
  of submitting a second run (R5). All **mutating** CFD jobs share the key
  `("cfd.write", scene)` — `cfd.run`, `cfd.upload`, `cfd.clean` and
  `cfd.meta` — so "Run Solver" cannot start on top of a running wind
  tunnel, and a clean cannot race an upload of the same files. Read-only
  `cfd.load_results` and `cfd.monitor` use their own keys and may run
  alongside.

### 4.4 The main-thread pump

```python
_MAIN_QUEUE = queue.Queue()
_TIMER = None

def _ensure_pump():
    """Call on the main thread only."""
    global _TIMER
    if _TIMER is None or not bpy.app.timers.is_registered(_TIMER):
        _TIMER = _pump_tick
        bpy.app.timers.register(_TIMER, first_interval=0.0, persistent=True)

def _pump_tick():
    try:
        deadline = time.monotonic() + 0.010      # bounded main-thread work
        while time.monotonic() < deadline:
            try:
                call = _MAIN_QUEUE.get_nowait()
            except queue.Empty:
                break
            call.run()                           # never raises (captured)
        if runner.needs_fast_tick() or not _MAIN_QUEUE.empty():
            return 0.1                           # a step is running / a commit is due
        if runner.active():
            return 0.5                           # only parked waits remain
        return None                              # idle: unregister
    except BaseException:
        logger.exception("job pump failed")
        return 0.5                               # do not let the timer die
```

Use `bpy.app.timers` rather than a modal operator with
`wm.event_timer_add` (the current `AsyncLoop` approach). A timer does not
depend on an operator staying alive, is not cancelled by Esc or another
modal operator, and can be marked `persistent=True` so it survives a file
load. A modal operator owns a timer only for its own lifetime, which is
the wrong lifetime for a job that may outlive the button press by hours.

Details that matter:

- **Register once, on the main thread.** Upstream discovered that
  registering a timer from a worker can silently drop the callback. Our
  worker never calls `bpy.app.timers`.
- **Do not return `None` while any job is active.** That would strand a
  worker blocked in `ctx.main(...)`.
- **Never let an exception escape.** Blender unregisters a timer that
  raises; the queue would then never be drained.
- **Bound the work per tick.** Loading 200 probe files in one tick would
  freeze the UI just as surely as the old loop. Process a small number
  of queued callbacks, or a time budget, and let the next tick continue.
- **Redraw only on change.** When a job's state or phase changes, call
  `tag_redraw()` on the relevant areas, throttled to ~4 Hz.

### 4.5 Job context and scripts

Jobs are generator functions. They may call HTTP directly; they `yield`
to wait.

```python
def wind_tunnel_script(ctx, plan):
    # launch_or_resume creates/requeues the task, uploads the plan's files,
    # marks them ready, and reports progress through ctx (see §4.8).
    task = ctx.call("starting task", launch_or_resume, ctx, plan)
    if plan.follow:
        task = yield from ctx.await_terminal(
            task["task_id"], timeout=plan.monitor_timeout
        )
    ctx.main("storing task", apply_task_to_panel, task, plan)
    return task
```

`ctx` is a `JobContext` bound to one `Job`:

```python
class JobContext:
    job: Job

    def phase(self, text, **detail): ...          # thread-safe update
    def log(self, message, level="info"): ...     # ring buffer + logger
    def progress(self, done, total=None, bytes_done=0, bytes_total=0): ...
                                                  # drives the panel counter

    def call(self, phase, fn, *args, **kwargs):
        self.job.check_cancel()
        self.phase(phase)
        return fn(*args, **kwargs)                # on the control thread

    def main(self, phase, fn, *args, **kwargs):
        """Run fn on the Blender main thread and return its value."""
        self.job.check_cancel()
        return call_on_main(self.job, fn, *args, **kwargs)

    def wait(self, seconds):
        return Wait(max(0.05, seconds))           # yielded by the script

    def await_terminal(self, task_id, timeout):
        deadline = time.monotonic() + timeout
        delay = 2.0
        while True:
            task = self.call("checking task", poll_task, task_id)
            if task and task.get("status") in TERMINAL:
                return task
            if time.monotonic() > deadline:
                raise JobTimeout(...)
            yield self.wait(delay)
            delay = min(delay * 1.5, 20.0)
```

`call_on_main()` puts a `_MainCall` object on `_MAIN_QUEUE` and waits on a
`threading.Event`. Rules:

- Called from the control thread only. If called on the main thread it
  executes inline (useful for headless mode).
- Times out (default 60 s) with `BlenderUnresponsive`, so a modal dialog
  left open for a long time does not wedge the job forever. The job is
  marked FAILED with an actionable message.
- The pump rejects a callback whose job's `scene_epoch` no longer matches
  the current scene (see §4.10).
- Because `ctx.main()` blocks the control thread, at most one such hop
  should be in flight. This is acceptable: the main thread being busy in a
  modal dialog means the whole UI is busy anyway.

### 4.6 Settings snapshot and request identity

Two globals are the trap: `bpy.context.scene.Compute...` and `USER[0]`.

#### Settings snapshot

```python
@dataclass
class RunSettings:
    project_name: str = ""
    project_number: str = ""
    project_id: str = ""
    project_data: str = ""
    task_name: str = ""
    task_id: str = ""
    task_data: str = ""
    run_local: bool = False
    instance_type: str = "c7i.2xlarge"
    num_nodes: int = 1
    max_runtime_minutes: int = 60
```

- `prepare` copies the live property group into `RunSettings` on the main
  thread.
- `view` functions keep duck-typing: they only use attributes, so they
  accept `RunSettings` unchanged.
- On completion, the main-thread apply step copies back the fields that
  matter (`project_id`, `project_data`, `task_id`, `task_name`,
  `task_data`).
- **Conflict policy:** a task id the user typed while the job ran is
  never overwritten. The job stores a `base_task_id` and only applies its
  result if the panel still has that value (or is empty).
- **Commit at the earliest safe point:** apply the project id as soon as
  `ensure_project()` returns, and the task id as soon as the task exists,
  both through `ctx.main(...)`. A later upload failure then leaves a
  usable panel instead of losing the newly created ids.

#### Request identity

`view._user()` currently calls `secrets.sync_user(login=True)`, which
reads `bpy.context.scene`. Make it thread-aware:

```python
# core/utils/compute/context.py
_local = threading.local()

def current_user():
    user = getattr(_local, "user", None)
    if user is not None:
        return user
    if threading.current_thread() is not threading.main_thread():
        # A worker forgot set_thread_user(); fail instead of touching bpy.
        raise RuntimeError("No request user on this worker thread")
    from ..secrets import sync_user
    return sync_user(login=True)

def set_thread_user(user):
    _local.user = user
```

```python
# core/utils/compute/view.py
def _user():
    return current_user()
```

Main thread, before submit:

1. `sync_user(login=True)` (may log in and write the panel).
2. `job.user = USER[0].clone()`.

Worker:
- `set_thread_user(job.user)` at the start of the script; clear it in
  `finally`.
- `User.request()` and `refresh_token()` mutate only the clone.

Completion (main thread, success or failure): merge `access_token`,
`refresh_token`, `memberships` and `company_id` from the clone into
`USER[0]` and the Authentication panel. This keeps a long run from
silently expiring the session, without a data race. If the user changed
the account or host in the panel while the job ran, drop the clone's
tokens instead of overwriting the new session.

Add `User.clone()` to `core/utils/compute/auth.py`; it is ~10 lines.

**Also add request timeouts.** `User._send()` currently calls
`Req.urlopen(request)` with no timeout. Every worker request must have
one, or a stalled connection leaves a job `RUNNING` forever:

```python
DEFAULT_TIMEOUT = 30       # metadata and polling
UPLOAD_TIMEOUT = 300       # file PUTs
response = Req.urlopen(request, timeout=timeout)
```

Expose `timeout` through `request()` and `_send()`.

### 4.7 Every gateway request runs in a job

#### 4.7.1 The rule

**No operator, panel, menu or timer callback performs gateway I/O.**
Preparing a request in Blender is main-thread work; sending it is not.
The only main-thread work in an action is `prepare` (§4.7.2) and the
`apply` callbacks the pump runs. Everything in between — submit, config,
upload, download, listing, delete, login, refresh, polling — runs on a
worker and reports through the job.

This replaces a per-action decision ("should this one be async?") with a
single rule. It is worth stating because the slowest actions in a large
case are not the model runs:

- uploading a case is one `PUT` per surface, per probe set and for the
  weather file;
- cleaning a case is a recursive listing plus one `DELETE` per file;
- loading results is a recursive listing plus one `GET` per sampled file;
- "Get or Create" is a project list + create + task list, all inline.

A 5,000-file case is 5,000 sequential round trips. Today each one blocks
the UI, and `clean_task()` adds `time.sleep(0.02)` between deletes
(`cfd/operators/compute.py:560`), so a clean alone freezes Blender for
minutes.

Enforcement, so the rule does not decay:

- `view._user()` returns the thread-local user (§4.6). Add a debug
  assertion in `User.request()` that raises when called from the main
  thread while the operator flag `operator_running` is set. A worker may
  call it; a panel callback may not.
- A test patch that records the calling thread name for every
  `User.request()` and asserts no call came from the main thread during
  a simulated button press.
- Code review checklist item: a new `_user().request(...)`,
  `put_task_file(...)`, `delete_task_file(...)`, `get_task_file(...)` or
  `list_task_*` call may only appear inside a job script.
- `GenericViewSet` in `view.py:37` bypasses `_user()` and calls
  `USER[0].request` directly. It is unused today; delete it or route it
  through `current_user()` so it cannot become a back door later.

#### 4.7.2 What is a request today

Every call site, its endpoint, and where it moves. `prepare` is the only
main-thread part in each row.

| Call site today | Endpoint(s) | Requests per press | Moves to |
| --- | --- | --- | --- |
| `list_projects` → `ensure_project` | `GET /v1/project` | 1 | `cfd.meta` job step |
| `create_project` / `patch_project` | `POST /v1/project`, `PATCH /v1/project/{id}` | 0–2 | `cfd.meta` job step |
| `list_project_tasks` / `find_named_task` / `get_task` | `GET /v1/project/{id}/task`, `GET /v1/task/{id}` | 1–N+1 | `cfd.meta` / `cfd.run` job steps |
| `submit_task` | `POST /v1/project/{id}/task` (+ `PATCH /v1/task/{id}` for the name) | 1–2 | `cfd.run` job step |
| `post_task_config` | `POST /v1/task/{id}/config` | 1 | `cfd.run` job step |
| `files_ready` | `POST /v1/task/{id}/files-ready` | 1 | `cfd.run` job step |
| `requeue_when_finished` | `POST /v1/task/{id}/requeue` | 1 + polling | `cfd.run` job step |
| `wait_until_finished` / `poll_task` | `GET /v1/task/{id}` | 1 per poll, up to 6 h | `ctx.await_terminal` |
| `upload_geometry` | `PUT /v1/task/{id}/file/foam/constant/triSurface/cfdGeom.stl` | 1 | `cfd.upload` step; zip or staged import above the 10 MiB cap (§4.7.7) |
| `upload_separate_surfaces` | `PUT .../triSurface/{name}.stl` | 1 per object | `cfd.upload` step; included in the zip where supported (§4.7.7) |
| `upload_setset` | `PUT .../cellSets.setSet` | 0–1 | `cfd.upload` step |
| `upload_epw` | `PUT .../weather/{name}.epw` | 1 (tens of MB, over the 10 MiB cap) | staged `upload-url` + `import` (§4.7.7) |
| `upload_probe_points` | `PUT .../system/probes/{name}.pts` | 1 per probe set | `cfd.upload` step |
| `ensure_case_task` (inside upload) | `POST /v1/project/{id}/task`, `POST .../config` | 0–2 | `cfd.run`/`cfd.upload` step |
| `list_task_tree` (probes, matrices, clean) | `GET /v1/task/{id}/file?path=...` | 1 per directory | one `GET ?recursive=true` where supported (§4.7.7) |
| `load_probe_file` | `GET /v1/task/{id}/file/{path}` | 1 per `.xy` file | `cfd.load_results` step |
| `load_field_result_matrix` | `GET /v1/task/{id}/file/{path}` | 1 per matrix file | `cfd.load_results` step |
| `_delete_files` (`clean_task`, `clean_processor_dirs`, `clean_mesh_files`) | `DELETE /v1/task/{id}/file/{path}` | 1 per file + `sleep(0.02)` | one bulk `POST /file/delete` where supported (§4.7.7) |
| `login` / `refresh` | `POST /api/session/login`, `GET /api/session` | 1–2 | job step; tokens merged on main |
| `open_in_browser` | none (launches the OS browser) | 0 | stays on main (`wm.url_open`) |
| `get_task_file` in `aiotasks.fetch_sync` | `GET /v1/task/{id}/file/{path}` | 1 | replaced by `cfd.load_results` |

The job kinds are deliberately few and map to panel groups:

| Job kind | Covers |
| --- | --- |
| `cfd.run` | project/task resolution, submit/requeue, config, uploads, `files-ready`, optional monitor |
| `cfd.monitor` | poll an existing task after a reload, no submit |
| `cfd.upload` | geometry/EPW/probe uploads on their own (e.g. the "Upload Geometry" button) |
| `cfd.clean` | list and delete case files, processor dirs, mesh files |
| `cfd.load_results` | probes and result matrices: list, download, apply |
| `cfd.meta` | login, refresh, "Get or Create", "Load IDs" |

Note: `probe_vwt()` and `load_thresholds()` currently mutate panel
properties (`auto_load_probes`, `probe_fields`, `task_case_dir`,
`probe_*_range`) before calling `load_probes()`. Do not carry that into a
job: put the overrides in the `RunPlan` in `prepare`, so the job never
depends on mutable scene state while it runs.

#### 4.7.3 A single file-transfer engine

Uploads, downloads and deletes are the same problem: many small HTTP
calls with per-item progress, retries and cancellation. Implement them
once in `core/jobs/transfer.py` and use it everywhere. Do not hand-roll a
loop in each operator again.

```python
@dataclass(frozen=True)
class TransferItem:
    path: str                 # task-relative path
    size: int                 # bytes; used for progress and skip-if-same
    kind: str                 # "file", "dir"

def upload_files(ctx, task_id, items, *, concurrency=4) -> TransferReport
def download_files(ctx, task_id, items, on_file, *, concurrency=4)
def delete_paths(ctx, task_id, paths, *, recursive=True) -> DeleteReport
def list_tree(ctx, task_id, root="") -> list[TransferItem]
def upload_url(ctx, task_id, path, size) -> str
def import_staged(ctx, task_id, key, path, **options) -> ImportReport
def upload_archive(ctx, task_id, path, items) -> ImportReport
```

`delete_paths`, `list_tree`, `upload_url`, `import_staged` and
`upload_archive` prefer the gateway's bulk endpoints and fall back to the
per-file loops when `GET /v1/meta/capabilities` does not advertise them
(§4.7.7). `upload_files` and `download_files` are the parallel per-file
paths, used for small sets and as the fallback.

Each function is a generator script fragment. It keeps at most
`concurrency` requests in flight using a `ThreadPoolExecutor`, yields
`Wait(0.02)` while at least one future is outstanding, and therefore
never blocks the control thread or the UI:

```python
def _send_one(task_id, item):
    """Runs on a pool thread: read, choose transport, retry. No bpy."""
    payload = read_payload(item)             # bytes, or a file object to stream
    # upload_file() picks the direct PUT or the presigned route (§4.7.4).
    return upload_file(task_id, item.path, payload, transport=item.transport)

def upload_files(ctx, task_id, items, *, concurrency=4):
    pending = {}                             # future -> item
    halted = False
    done = failures = 0
    total = sum(item.size for item in items)
    sent = 0
    it = iter(items)
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="cfd-upload") as pool:
        while True:
            while not halted and len(pending) < concurrency:
                item = next(it, None)
                if item is None:
                    break
                ctx.check_cancel()
                # The pool thread does the blocking read and the request.
                pending[pool.submit(_send_one, task_id, item)] = item
            if not pending:
                break
            finished, _ = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
            for future in finished:
                item = pending.pop(future)
                try:
                    future.result()          # raises RequestError after retries
                    done += 1
                    sent += item.size
                except Exception as error:
                    failures += 1
                    ctx.log(f"upload failed: {item.path}: {error}", level="error")
                    halted = True            # a quota/auth error will hit the rest
            ctx.progress(done, len(items), sent, total)
            yield ctx.wait(0.02)
    if failures:
        raise TransferError(f"{failures} of {len(items)} files failed; see the log")
    return TransferReport(done, failures, total)
```

Behaviour that the engine owns, so no call site has to remember it:

- **Bounded concurrency (default 4).** One request at a time is slow on a
  high-latency link; 5,000 at once trips the gateway and the EFS quota.
  Make it a preference (`Add-on Preferences > Compute > Concurrent
  requests`) with a conservative default.
- **Per-file and aggregate progress.** `ctx.progress(done, total,
  bytes_done, bytes_total)` drives the panel text, e.g.
  `uploading 37/412 files (18.2 MB / 96 MB)`. Log one line per file at
  debug and one summary per 10% at info, not one line per file at info.
- **Retries with backoff.** `429`, `500`, `502`, `503`, `504` and socket
  timeouts are retried up to 4 times with exponential backoff plus
  jitter; honour `Retry-After` when present. `PUT` and `DELETE` are
  idempotent, so this is safe.
- **Cancellation between files.** A cancel stops scheduling new items and
  lets in-flight requests finish or time out; it never leaves a request
  running with no one to read the result.
- **Fail fast, report all.** If one file fails, stop scheduling new ones
  (a permissions or quota failure will fail the rest too) but report how
  many succeeded, so a retry only re-sends what is missing.
- **Skip unchanged.** For a repeated "Upload Geometry" or a resumed run,
  compare `list_task_files` size (and `sha256` when cheap) with the local
  payload and skip identical files. A large case then re-uploads only
  what changed instead of 400 MB every press.
- **Size-aware transport.** See §4.7.4.
- **Bounded memory.** `read_payload` returns a `bytes` value for small
  items and an open file (a spooled temp file from `prepare`, or the
  source path for an EPW) for large ones; `upload_file` streams the file
  instead of reading it whole. The main thread never holds a 100 MB EPW
  or a 200 MB STL as a Python string.

#### 4.7.4 Payload sizes and the presigned upload route

The direct file endpoint is not sized for every payload:

- `PUT /v1/task/{tid}/file/{path}` enforces `FILE_SIZE_CAP_BYTES`
  (default 10 MiB) per file and `TASK_QUOTA_BYTES` (default 1 GiB) per
  task. The compose stack raises these to 1 GiB and 8 GiB
  (`compute-api-gateway-serverless/docs/ARCHITECTURE.md`).
- `POST /v1/task/{tid}/upload` returns a presigned S3 `PUT` for a key the
  server builds as `{company}/{project}/{task}/{filename}`; the filename
  is flat. `POST /v1/upload` presigns a key under `inputs/`.

A wind-tunnel STL for a city block and a 50–100 MB EPW can both exceed
the default cap, so the transfer engine must choose the transport:

| Payload | Path |
| --- | --- |
| under the cap | `put_task_file` (direct `PUT`) |
| over the cap | `POST /file/upload-url` → `PUT` the presigned URL → `POST /file/import` (§4.7.7) |
| many files | one zip: `upload-url` → `PUT` → `import` with `archive: "zip"` |
| local files | unchanged: the compose stack's raised caps |

The older `POST /v1/task/{tid}/upload` route (a flat filename under the
task prefix) is for payloads and is not used for case files: it never
moves the object into EFS. The `file/import` step is the commit point,
and its exact request/response shape is specified in
`compute-api-gateway-serverless/docs/BULK_FILE_OPS.md` §5.

Tests cover the threshold with a fake client, so the branch is exercised
without a 100 MB fixture.

#### 4.7.5 Deletes and listings

`clean_task()` is currently the worst offender: `list_task_tree()` is one
`GET` per directory, then `_delete_files()` sends one `DELETE` per file
with `time.sleep(0.02)` between them, all on the main thread. For a
wind-tunnel case with one time directory per angle that is thousands of
files.

Move all three delete commands to a `cfd.clean` job with the transfer
engine:

```python
def clean_script(ctx, plan):
    items = ctx.call("listing case files", list_tree, plan.task_id)
    targets = [item for item in items if plan.keep(item)]
    if not targets:
        return {"deleted": 0, "kept": len(items)}
    report = yield from delete_paths(ctx, plan.task_id, targets, recursive=True)
    return {"deleted": report.done, "failed": report.failed}
```

Rules:

- Keep the existing semantics: `clean_task` keeps `logs/` and `config/`;
  `clean_processor_dirs` matches `(^|/)processor[0-9]+/`;
  `clean_mesh_files` matches the `polyMesh` prefix plus `case.foam` and
  `system/blockMeshDict`.
- Treat `404` as success (already deleted), so a retried job converges.
- Delete files before directories; sort deepest-first as today.
- Report progress `deleting 812/4,410`, not one log line per delete.
- Never delete while a run is `RUNNING`: the job checks the task status
  first and fails with an actionable message instead of racing the
  runner.
- Interactive confirmation stays in the operator (a popup before the job
  is submitted); the job itself is non-interactive.

Listings get the same treatment: `list_task_tree` recursion is N+1
requests, so it runs inside the job with `ctx.progress` and a directory
cache for the duration of the job. Do not cache it in the scene.

#### 4.7.6 Downloads and result loading

Downloads already move to `cfd.load_results` (§5.1). Use the same engine:

- `download_files(..., concurrency=2)` — small because the main thread
  applies one file per tick, so a large prefetch only costs memory.
- Each file's payload is handed to `ctx.main(...)`, which runs
  `handle_probe_data` / `handle_result_matrix_data` on the main thread.
- A failed file is logged and skipped, and the job ends with
  `{"loaded": n, "failed": m}`; one bad sample must not lose the other
  400.
- Reading from `local_task_dir()` (a local run) uses the same job and
  progress, but `plan.read` does `open()` instead of `get_task_file()`.
  Local disk reads are still worker work: `os.walk` over a large case can
  take seconds.

#### 4.7.7 Bulk endpoints, staged uploads and archives

One request per file is the real cost on a large case, not the size of
each request. The gateway gains bulk routes; the add-on uses them when
the deployment has them. Full specification:
`compute-api-gateway-serverless/docs/BULK_FILE_OPS.md`.

| Add-on operation | Today | With the gateway changes |
| --- | --- | --- |
| `cfd.clean` | 1 `DELETE` per file | one `POST /file/delete` with the path list |
| `list_task_tree` | 1 `GET` per directory | one `GET /file?recursive=true` |
| Upload geometry | 1 `PUT` per surface | one zip through `upload-url` + `import` |
| Upload an EPW over 10 MiB | rejected by `FILE_SIZE_CAP_BYTES` | staged `upload-url` + `import` |
| Load 400 probe files | 400 sequential `GET`s | 400 `GET`s at concurrency 4–8 (no server zip; see below) |

##### Capability handshake

`GET /v1/meta/capabilities` returns a small boolean map
(`file_tree`, `file_bulk_delete`, `file_import`, `file_upload_url`,
`archive_upload`, `archive_download`). The add-on reads it once per
session, caches it, and treats a missing key as `false`. This keeps an
older gateway working and lets the two repositories ship independently.

##### Bulk delete

`cfd.clean` sends every target path in one request
(`{"paths": [...], "recursive": true, "ignore_missing": true}`) and gets
back deleted paths, per-path failures and `freed_bytes`. That removes
both the 4,000-call loop and the 20 ms sleep between deletes, and the
job still reports progress (`deleting 812/4,410`).

- `ignore_missing: true` makes a retried job converge.
- A directory requires `recursive: true`; the client always sets it and
  never sends the task root.
- If the request is over the gateway's entry limit (`413`), split the
  path list into chunks of 1,000 and continue. Cancellation is checked
  between chunks.
- `clean_task` can send the **top-level entries to remove** with
  `recursive: true` (everything except `logs/` and `config/`) and skip
  the listing entirely. `clean_processor_dirs` and `clean_mesh_files`
  still need a recursive listing to apply their filters.

##### Recursive listing

`list_tree()` asks for the whole tree in one call and stops early with
`truncated: true` on the gateway limit. If truncated, fall back to
per-directory listing from the deepest returned directory rather than
failing.

##### Staged uploads and large files

The direct `PUT` is capped at `FILE_SIZE_CAP_BYTES` (10 MiB by default),
which a city STL and a real EPW both exceed. The add-on uses two steps
for anything over the threshold:

1. `POST /file/upload-url` with `{path, size, sha256}` returns a
   presigned `PUT` and a staged `key`;
2. the worker `PUT`s the bytes to S3 (no 10 MiB cap, no Lambda in the
   data path) and calls `POST /file/import` with the key and the
   destination path.

`prepare` resolves the path; the worker streams the bytes to the
presigned URL, and the gateway deletes the staged object after a
successful import. The import is the commit point: the file is not in the
case tree until it succeeds, so a failed upload leaves no half-file.

##### Zip upload

`upload_archive()` zips the payload set in a worker (a
`tempfile.SpooledTemporaryFile` or a temp file on disk), then follows
the same presign → `PUT` → `import` flow with `archive: "zip"`.

- Entry names are the **task-relative paths**, so extraction reproduces
  the case tree exactly; no client-side root stripping guesswork.
- Use `ZIP_DEFLATED` level 1: ASCII STL and OpenFOAM dictionaries
  compress 4–8×; binary fields gain little. Level 1 keeps the CPU cost
  low on the main-thread-free worker.
- Progress counts two phases: `compressing 120/412 files` and
  `uploading 18.2 MB / 96 MB`, then `extracting` reported by the import
  response.
- The job does not mark the task ready until import succeeds, so
  `files-ready` keeps its position after all case files exist.
- If `archive_upload` is not advertised, use `upload_files` (parallel
  per-file) and `import_staged` for any file over the cap.

##### Zip download stays out of scope

`archive_download` is expected to be `false` for the first
implementation: the HTTP API has a 10 MB response cap and a 30 s
integration timeout, so a case cannot be zipped through it. Downloads
therefore stay parallel `GET`s at bounded concurrency (4–8, default 4).
The gateway document records the async-archive option in case a
single-file "Download case" button is later required; the add-on only
needs `download_archive()` when that capability appears.

##### Ordering and safety

- Uploads (per-file or zip) complete before `files-ready`.
- Deletes only run when the task is terminal; the job checks status
  first (already required in §4.7.5).
- Bulk calls are retried with the same backoff rules as the per-file
  engine; `DELETE` and `import` with `overwrite: true` are idempotent.
- Every bulk response is recorded in the job's result so the panel can
  say "412 files, 96 MB, 2 skipped" rather than just "done".

#### 4.7.8 What stays on the main thread

Only these:

- `prepare`: read properties, `bpy.path.abspath`, `domain_json`,
  `snappy_json`, `to_json`, STL export, probe point sampling, collecting
  upload payloads, `sync_user(login=True)`.
- `apply`: write task/project ids, store tokens, create/colour result
  objects.
- Panel draw and `wm.url_open` (opening a browser is not a gateway call).

Everything else is a job. If a future feature needs a new gateway call,
it goes in a job script; it does not get to call `_user()` from an
operator.

### 4.8 Run pipeline

The current `launch_task()` mixes three things: waiting for an existing
run, submitting, and uploading. Split it without duplicating gateway
logic:

1. Add `settings`-only helpers that return data instead of mutating the
   scene:
   - `ensure_project(settings)` already does this (it mutates the passed
     object, which is the snapshot).
   - `reusable_task(settings)` / `reusable_named_task(...)` already do.
2. Add `launch_task(..., wait=True)` and a small `TaskBusy` exception:
   - With `wait=False`, if the reused task is non-terminal, raise
     `TaskBusy(task)` instead of entering `requeue_when_finished()`.
   - The job catches `TaskBusy`, yields `await_terminal(...)`, then calls
     `launch_task(..., wait=False)` again.
   - This keeps the control thread free; a multi-hour previous run parks
     the job instead of blocking all jobs.
3. Change the `upload` callback to receive the task:
   `upload(task)`. The existing call sites become
   `upload=lambda task: upload_files(task, plan.uploads)`, which only
   performs HTTP PUTs.
4. Keep the order: `post_task_config` → uploads → `files_ready`.

Script sketch:

```python
def cfd_run_script(ctx, plan):
    while True:
        try:
            task = ctx.call("starting task", launch_task,
                            plan.settings, plan.name, plan.config,
                            task_type=plan.task_type,
                            upload=lambda task: upload_all(ctx, task, plan.uploads),
                            wait=False)
            break
        except TaskBusy as busy:
            ctx.phase(f"waiting for the previous run of {busy.task['task_id']}")
            yield from ctx.await_terminal(busy.task["task_id"], plan.queue_timeout)

    if plan.follow:
        task = yield from ctx.await_terminal(task["task_id"], plan.monitor_timeout)
    ctx.main("storing task", apply_task_to_panel, task, plan)
    return task
```

`apply_task_to_panel()` is the final scene write: it applies the snapshot
fields to the live property group (the same values `store_task()` would
have written) subject to the conflict policy in §4.6, then calls
`tag_redraw()`.

### 4.9 Monitoring

`wait_until_finished()` stays for synchronous callers and headless use.
The job uses `ctx.await_terminal()` instead:

- Poll interval starts at 2 s and backs off to 20 s. A 6-hour run should
  not send 10,800 requests.
- Transient gateway errors (`429`, `500`, `502`, `503`, `504`) are
  retried with the same backoff; `poll_task()` already returns `None`
  for those.
- A non-transient error fails the job with the gateway message.
- Progress text: `status`, elapsed minutes, and `progress`/`percent` if
  the task record carries it. Update the job's `detail`, not the scene.
- Timeout: `max_runtime_minutes` plus a 15-minute grace period, instead
  of the blanket 6 hours.

### 4.10 Re-attaching after a file load or a Blender restart

Closing Blender kills daemon threads but **does not stop the run**: the
run is a gateway task, and for `run_local` it is a compute-runner
process. This is the desired behaviour (R3).

What survives in the `.blend` today is the task id and the last task JSON
(`store_task()` writes `task_id` and `task_data`). That is enough to
re-attach.

Proposal:

- Keep a small persisted job marker in the scene:
  `last_job_kind: str`, `last_job_task_id: str`, `last_job_started: str`,
  `resume_monitor: bool = True`.
- Add a `@persistent` `load_post` handler that increments a module-level
  `scene_epoch` and cancels active jobs whose `scene_epoch` is older. The
  worker's network calls may still be in flight; their `ctx.main()`
  callbacks are rejected, so nothing is applied to the wrong scene.
- After load, the pump (or a `first_interval=2.0` timer) checks the
  marker. If the task is non-terminal and `resume_monitor` is on, submit
  a `cfd.monitor` job. It polls in the background and updates the panel.
- If the task is terminal, just refresh the panel from `task_data`; do
  not contact the gateway until the user asks.
- If there is no task marker, do nothing.
- Cancelling a job because the scene changed stops polling and scene
  writes, but does not abort an in-flight submit/upload/`files-ready`.
  That is intentional: tearing it off halfway can leave a task stuck in
  `awaiting_files`. The server task may therefore start and run to
  completion even though the new scene no longer follows it.

Conflict and safety rules:

- A job only applies results to the scene it was born in: `scene_epoch`
  must match. `scene_file` is informational only, because
  `bpy.data.filepath` changes on Save As.
- Never write tokens or job state into the `.blend` beyond the task id
  and marker fields.

### 4.11 Cancellation

There are two distinct operations:

| Action | Meaning | Implementation |
| --- | --- | --- |
| Stop following | Stop polling/loading; the server run continues | `job.cancel.set()`; the script checks at each `call()` and wake-up; state → `CANCELLED` |
| Cancel the run | Ask the gateway to tear the task down | `POST /v1/task/{id}/cancel` (documented in `compute-api-gateway-serverless/docs/ARCHITECTURE.md`) |

- The panel gets a **Cancel** button while a job is active. Default
  behaviour is "stop following".
- A second control (or a confirmation popup, using the existing
  `core/menus/popup.py` pattern) offers "also cancel the task on the
  server". This destroys work and can cost credits, so it is not the
  default.
- On add-on unregister, set every job's cancel event and stop the
  control thread with a short join. Do **not** cancel server tasks.
- On Blender exit, `atexit` sets the cancel events as a best effort.
  Daemon threads may be terminated abruptly; keep worker code free of
  locks held across I/O and never hold a lock while blocking.
- Cancellation during a blocking `urlopen()` cannot interrupt the call.
  With the new timeouts it ends within at most the request timeout; do
  not pretend it is instantaneous.

### 4.12 Failure taxonomy and retries

| Code | Cause | Job behaviour |
| --- | --- | --- |
| `auth_required` | no token / no company id | fail before submit; point at the Authentication panel |
| `auth_failed` | login or refresh rejected | fail; merge any refreshed tokens |
| `network` | DNS, connect or read timeout | retry safe calls (GET/PUT/DELETE) with backoff; fail after N attempts |
| `submit_unknown` | timeout during `POST /project/{id}/task` | do **not** retry; fail with "the task may have been created; check the task list" |
| `gateway_http` | other non-2xx | fail with status and message |
| `task_failed` | terminal status `FAILED` | fail; show the task id and a "Open in Browser" action |
| `task_cancelled` | terminal status `CANCELLED` | state CANCELLED |
| `job_timeout` | no terminal status within the budget | fail; the run continues on the server |
| `blender_unresponsive` | `ctx.main()` timed out | fail; tell the user a dialog or modal operator was blocking Blender |
| `unexpected` | anything else | fail with traceback in the job events and the log |

Retry rules must respect idempotency:

- `GET`, `PUT`, `DELETE` are safe to retry.
- `POST /task/{id}/config` overwrites the config; retrying is harmless.
- `POST /project/{pid}/task` is **not** safe to retry without an
  idempotency key. The gateway architecture document lists an
  `Idempotency-Key` as an open question; until it exists, a submit
  timeout is reported, not retried.

Log lines should carry the job id and task id:
`job=3f2a cfd.run task=tid-1 upload 2/5`.

### 4.13 UI

- A "Jobs" box at the top of the CFD panel:
  - label and phase (`Virtual wind tunnel — waiting for task, 12 min`);
  - a progress counter for bulk work
    (`uploading 37/412 files — 18.2 MB / 96 MB`), hidden when
    `progress_total` is 0;
  - task id and status;
  - elapsed time;
  - Cancel and Open in Browser buttons;
  - last error, if any.
- Read state from `jobs.snapshot()`; do not store live job state in scene
  properties (that dirties the file and can be undone).
- Disable run, upload and clean buttons while a mutating job
  (`("cfd.write", scene)`) is active; allow result loading while a run is
  active.
- Optional status bar text while a job is active
  (`workspace.status_text_set`), cleared on finish. Keep the panel as the
  source of truth.
- `tag_redraw()` only when the visible state changes.

### 4.14 Headless / background mode

`bpy.app.timers` needs Blender's GUI event loop; in
`blender --background` there is no reliable event pump. Therefore:

- `jobs.run_blocking(script, plan)` executes the same generator to
  completion on the calling thread, with `ctx.main()` running inline.
- Use it in tests and in any future headless CLI.
- Do not silently fall back: if a timer cannot be registered, the UI
  path logs an error and tells the user to use the blocking entry point.

This also makes the runner unit-testable with a fake `bpy` module.

### 4.15 Coexisting with the MCP-for-Blender add-on

If the AI bridge in `compute-runner/docs/BLENDER_MCP.md` is built, two
add-ons can be enabled in one Blender session:

| | MCP-for-Blender | This add-on |
| --- | --- | --- |
| Listener | TCP socket, one daemon thread, one handler thread per client (`addon.py:1542-1660`) | none in v1; buttons only |
| Ingress queue | `command_queue` | `_MAIN_QUEUE` (results) + wake-up heap |
| Pump | `_drain_command_queue`, `bpy.app.timers`, returns `0.05` (`addon.py:1660-1699`) | `_pump_tick`, returns `0.1` / `0.5` / `None` |
| Work per tick | drains **every** queued command, each executed synchronously | one bounded batch of main-thread applies |
| Worker thread | none; a command is the main thread's work | control thread + bounded I/O pool |
| Scene properties | `Scene.blendermcp_*` | `Scene.Compute` |
| Operators | `blendermcp.*` | `scene.compute_operators_*` |

#### 4.15.1 What "two event loops" actually means

There are two *listeners* and two *queues*, but only **one Blender main
thread**. Both pumps are `bpy.app.timers` callbacks, so they run one after
the other, never concurrently. There is no data race on `bpy` data. What
exists is **interleaving at tick boundaries**: neither pump sees the other
as a transaction.

Two facts from the upstream source make this concrete:

- `_drain_command_queue` loops `get_nowait()` until the queue is empty
  (`addon.py:1669-1671`). A burst from one MCP client delays the other
  client's commands, and a single long command delays **both** pumps,
  because the main thread is held.
- `execute_command` runs the handler synchronously (`addon.py:1684`,
  `1782`). A 30-second mesh operation or a render is a 30-second gap in
  every timer callback, ours included.

Two MCP servers *can* share that one listener: the server accepts multiple
clients (`listen(5)`, one handler thread each, `addon.py:1548-1552`,
`1631-1660`), and commands are serialised through the single queue. That
is already a "single event loop for both MCP servers" — for **commands
the official add-on knows how to dispatch**.

#### 4.15.2 Interleaving scenarios worth designing for

| Scenario | What goes wrong | Mitigation |
| --- | --- | --- |
| Our job is applying probe files one per tick; the AI issues `execute_code` that deletes the source mesh | Later applies cannot find the object names | Re-resolve names every apply, fail that file gracefully; the interactive lease (§4.15.4) pauses applies |
| Our job submits a VWT; another client calls `bpy.ops.scene.compute_operators_cfd(command="run_wind_tunnel")` through `execute_code` | Two submissions, two billed runs | The operator path shares the job dedupe key `("cfd.write", scene)` and returns the active job; it never submits a second run |
| A long `execute_code` (boolean, import, render) runs for 60 s | Both pumps stall; a `ctx.main()` hop times out | `ctx.main()` reports `blender_unresponsive`; the job fails with an actionable message and the network run continues |
| The AI undoes (`bpy.ops.ed.undo`) while results are applying | Half a result set disappears | Wrap each apply batch in one `undo_push` group; results are regenerable from the task |
| Two MCP servers both ask to start the same run | Duplicate submit | Dedupe key in the add-on plus gateway idempotency when available |
| The AI selects objects and a background apply changes the selection | Wrong objects probed | `prepare` captures names, never relies on live selection in a later tick |

None of these is a crash. They are ordering and ownership problems, which
means they can be handled by a contract rather than by merging code.

#### 4.15.3 Options

| Option | Who owns the listener | One queue? | Cost | Verdict |
| --- | --- | --- | --- | --- |
| **A. Two add-ons, two pumps** (bridge plan) | official + ours | no | none beyond coordination | ships now |
| **B. Official listener + command registration hook** | official | yes for MCP traffic | needs an upstream extension point; our buttons still use our pump | best single-loop outcome |
| **C. Our listener implements the official protocol and tool surface** | ours | yes | reimplement a large, fast-moving tool surface; protocol skew; licence care | reject |
| **D. Fork/patch the official add-on and merge our pump** | fork | yes | GPL distribution, fork maintenance, still two installs unless upstream absorbed | last resort |
| **E. One coordinator MCP server, two add-ons, interactive lease** | official + ours | no | a small contract in the server and our add-on | pairs with A |

**A + E is the shipping plan. B is the only clean path to one queue for
MCP traffic.** C sounds like "roll the loop into procedural-compute", but
it actually means reimplementing the official add-on's dispatch table in
our repo; that surface is what the official MCP server calls (`get_scene_info`,
`execute_code`, asset tools, and the rest, `addon.py:1810-1830`). We do not
want to own it. D is technically possible but GPL-encumbers any merged
code and ties us to a fork of an actively changing add-on.

#### 4.15.4 The coordination contract (works with A or B)

1. **One coordinator.** Our MCP server is the only process that drives both
   add-ons. It brackets calls to the official add-on with
   `compute_begin_interactive` / `compute_end_interactive` on ours.
2. **Interactive lease.** While held, our add-on refuses new mutating jobs
   (`cfd.write`) and defers `APPLYING` main-thread steps. The network
   worker keeps running; only scene writes pause. Read-only status calls
   stay allowed. This gives the AI a stable scene without touching the
   GPL add-on.
3. **Dedupe.** `("cfd.write", scene_epoch)` as already specified. A second
   request returns the active job and its `job_id`; it never submits.
4. **Status is public.** `compute_status` returns
   `{jobs, interactive, scene_epoch, task_id, busy_reason}` so the agent
   can wait instead of guessing.
5. **Tick-atomic mutations.** Any `apply` either completes in one tick or
   is explicitly resumable and re-resolves its targets by name. This is
   what makes interleaving benign under option A.
6. **Undo boundaries.** One `undo_push` per apply batch; document that
   results are regenerable from the task rather than undoable piecemeal.
7. **Bounded commands.** If B is adopted, ask upstream for a per-tick
   budget or per-client fairness; the current drain-all loop can starve
   the second client.
8. **Fail closed on ambiguity.** If a job needs a scene that the lease or
   `scene_epoch` says has changed, fail with `stale_scene`; do not guess.

#### 4.15.5 Would a single loop be better?

It depends on what "better" means.

- **Ordering and observability:** yes. One queue gives a total order for
  commands, one busy state, one place to check leases, one set of log
  lines. That is valuable when an AI drives geometry and runs in the same
  session.
- **Throughput:** no. A single pump still executes one command at a time
  on the main thread. If the official `execute_code` blocks for 30 s,
  every job in the same loop waits too. Merging loops without making both
  sides non-blocking makes the stall *worse*, because now the only pump
  is stuck.
- **Isolation:** two pumps are better. An exception in one timer
  unregisters only that timer (Blender's behaviour), and the other add-on
  keeps working. Both upstream and our pump catch `BaseException` for
  this reason; a single pump must be equally crash-proof.
- **Licence and maintenance:** two add-ons are much better. No GPL code in
  `procedural_compute`, no fork, independent releases.

So: **do not move the listener into this add-on.** If a single loop is
wanted, get it by adding a command-registration hook to the *official*
add-on (option B), so the loop stays where the protocol and the tool
surface already live. Our add-on keeps its pump for button-driven work
either way, because the MCP add-on is optional.

---

## 5. Proposed modules and API

```
procedural_compute/core/jobs/
    __init__.py      # submit, cancel, snapshot, run_blocking, register/unregister
    job.py           # Job, JobState, JobContext, Wait, errors
    runner.py        # control thread, wake-up heap, generator advance
    main_queue.py    # _MainCall, call_on_main, pump_tick (imports bpy lazily)
    settings.py      # RunSettings.from_scene(), apply_to_scene()
    transfer.py      # upload/download/delete/list + staged import and zip (above)
    capabilities.py  # GET /v1/meta/capabilities, cached per session
```

`procedural_compute/core/jobs/__init__.py`:

```python
def submit(*, kind, label, script, plan,
           dedupe_key=None, on_done=None, on_error=None) -> Job:
    """Create and start a job. Call on the main thread only.

    Deduplicates by dedupe_key (default: kind + scene_epoch; mutating CFD
    jobs all pass ("cfd.write", scene_epoch)). on_done/on_error run on the
    main thread and must not raise.
    """

def cancel(job_id, *, server=False) -> None:
    """Stop following; optionally POST /v1/task/{id}/cancel."""

def snapshot() -> list[JobSnapshot]:
    """Copy of the visible job rows; safe to call from a panel draw."""

def run_blocking(kind, label, script, plan, *, on_done=None, on_error=None):
    """Synchronous execution for tests and blender --background."""

def register() -> None:
    """Hook load_post, atexit, and the timer; called from core.register()."""

def unregister() -> None:
    """Cancel jobs, unregister the timer and handlers."""
```

`procedural_compute/core/jobs/transfer.py` (§4.7.3):

```python
def upload_files(ctx, task_id, items, *, concurrency=4) -> TransferReport
def download_files(ctx, task_id, items, on_file, *, concurrency=4)
def delete_paths(ctx, task_id, paths, *, recursive=True) -> DeleteReport
def list_tree(ctx, task_id, root="") -> list[TransferItem]
def upload_url(ctx, task_id, path, size) -> str
def import_staged(ctx, task_id, key, path, **options) -> ImportReport
def upload_archive(ctx, task_id, path, items) -> ImportReport
```

`delete_paths`, `list_tree`, `upload_url`, `import_staged` and
`upload_archive` prefer the gateway's bulk endpoints and fall back to the
per-file loops when `GET /v1/meta/capabilities` does not advertise them
(§4.7.7). `upload_files` and `download_files` are the parallel per-file
paths, used for small sets and as the fallback.

Operator wiring (`cfd/operators/compute.py`):

```python
def run_wind_tunnel(self, context):
    plan = build_wind_tunnel_plan(context)      # main thread; may raise
    jobs.submit(
        kind="cfd.run",
        label="Virtual wind tunnel",
        script=cfd_run_script,
        plan=plan,
    )
    self.report({'INFO'}, "Virtual wind tunnel started; Blender stays usable")
    return {'FINISHED'}
```

`build_wind_tunnel_plan()` is the extracted body of today's
`run_wind_tunnel()` minus `launch_cfd_task()`: it reads properties,
builds `config`, collects probe points and returns a `RunPlan` with
`settings`, `config`, `uploads`, `follow`, and timeouts.

For `probe_vwt()` the follow-on load is not part of the run script:
`on_done` (running on the main thread) submits a second job:

```python
def after_probe_run(task):
    if task.get("status") != "COMPLETED":
        return
    if not bpy.context.scene.Compute.CFD.postproc.auto_load_probes:
        return
    jobs.submit(
        kind="cfd.load_results",
        label="Loading VWT probes",
        script=load_probes_script,
        plan=probe_load_plan(context, task),
    )
```

### 5.1 Result loading script

```python
def load_probes_script(ctx, plan):
    items = ctx.call("listing results", plan.list_files)   # HTTP or os.walk
    if not items:
        ctx.log("No probe result files found", level="warning")
        return {"loaded": 0}
    report = yield from download_files(
        ctx, plan.task_id, items,
        on_file=lambda name, payload: ctx.main("applying result", plan.apply, name, payload),
        concurrency=2,
    )
    return {"loaded": report.done, "failed": report.failed}
```

`plan.apply` is `handle_probe_data` (or `handle_result_matrix_data`),
bound with the scale, colour map and fields captured in `prepare`. The
`ctx.main()` hop throttles the downloader to the main thread's pace, so
memory stays bounded and each tick does one file.

### 5.2 Main queue and pump

```python
class _MainCall:
    __slots__ = ("job", "fn", "args", "kwargs", "done", "value", "error")

    def run(self):
        try:
            # Drop work for a job that was cancelled or failed while this
            # call sat in the queue (e.g. after a main-thread timeout).
            if self.job.cancel.is_set() or self.job.is_terminal():
                return
            if self.job.scene_epoch != jobs.current_scene_epoch():
                raise StaleScene(...)
            self.value = self.fn(*self.args, **self.kwargs)
        except BaseException as exc:
            self.error = exc
        finally:
            self.done.set()

def call_on_main(job, fn, *args, timeout=60.0, **kwargs):
    if threading.current_thread() is threading.main_thread():
        return fn(*args, **kwargs)
    call = _MainCall(job, fn, args, kwargs)
    _MAIN_QUEUE.put(call)
    if not call.done.wait(timeout):
        raise BlenderUnresponsive(
            "Blender's main thread did not run the job callback within "
            f"{int(timeout)} s. Close any open dialog and retry."
        )
    if call.error is not None:
        raise call.error
    return call.value
```

### 5.3 Runner loop (sketch)

```python
class Runner:
    def _loop(self):
        while self._running:
            with self._cv:
                now = time.monotonic()
                while self._waiters and self._waiters[0][0] <= now:
                    _, job = heapq.heappop(self._waiters)
                    self._ready.append(job)
                if not self._ready and not self._submitted:
                    timeout = (self._waiters[0][0] - now) if self._waiters else None
                    self._cv.wait(timeout)
                    continue
                if not self._ready:
                    self._cv.wait(0)
                    continue
                job = self._ready.popleft()
            self._advance(job)

    def _advance(self, job):
        try:
            yielded = next(job.iter)
        except StopIteration as stop:
            job.finish(stop.value)
            return
        except Cancelled:
            job.cancel()
            return
        except BaseException as exc:
            job.fail(exc)
            return
        if isinstance(yielded, Wait):
            job.state = JobState.WAITING
            with self._cv:
                heapq.heappush(self._waiters, (time.monotonic() + yielded.seconds, job))
                self._cv.notify()
```

A job is started by putting it in `_submitted`, then the loop advances it
on the control thread. `jobs.submit()` is main-thread-only and only
touches the lock-protected queues and calls `_ensure_pump()`.

---

## 6. File-by-file changes

| File | Change |
| --- | --- |
| `procedural_compute/core/jobs/*` (new) | Runner, job model, context, main queue, settings snapshot |
| `procedural_compute/core/jobs/transfer.py` (new) | Bounded-concurrency upload/download/delete/list engine with progress and retries; bulk delete, recursive list, staged import and zip upload with per-file fallback (§4.7.3, §4.7.7) |
| `procedural_compute/core/jobs/capabilities.py` (new) | Reads and caches `GET /v1/meta/capabilities`; gates bulk/archive paths |
| `procedural_compute/core/__init__.py` | Call `jobs.register()` in `register()` and `jobs.unregister()` in `unregister()` |
| `procedural_compute/core/utils/compute/context.py` (new) | Thread-local current user; replaces the direct `sync_user` call in `view._user()` |
| `procedural_compute/core/utils/compute/auth.py` | `User.clone()`; `timeout` on `request()`/`_send()` |
| `procedural_compute/core/utils/compute/view.py` | `_user()` uses `current_user()`; delete or adapt `GenericViewSet` (direct `USER[0]`); add `cancel_task()`; `launch_task(..., wait=True)` with `TaskBusy`; `upload(task)`; `upload_file(task_id, path, payload, transport=None)` that streams the payload and picks direct `PUT` vs presigned (§4.7.4); optional `on_poll` on `wait_until_finished()` |
| `procedural_compute/core/utils/secrets.py` | Add a main-thread assertion or comment at `sync_user()`; add a token-merge helper used by the apply step |
| `procedural_compute/cfd/operators/compute.py` | Split each blocking command into `build_*_plan()` + `jobs.submit()`; remove the `wait_for_task()` call at line 688; split `upload_geometry`/`upload_epw`/`upload_probe_points` into `prepare_*` (payloads) + jobs; move `clean_*` and `load_*` bodies into scripts calling `transfer.py` |
| `procedural_compute/cfd/jobs.py` (new) | `cfd_run_script`, `cfd_upload_script`, `cfd_clean_script`, `cfd_meta_script`, `cfd_monitor_script`, `load_probes_script`, plan builders, `apply_task_to_panel` |
| `procedural_compute/cfd/properties/scene/control.py` | Draw the Jobs box with file/byte progress; disable run/upload/clean buttons while a mutating job is active |
| `procedural_compute/cfd/properties/scene/task.py` | Persisted job marker fields (`last_job_*`, `resume_monitor`) |
| `procedural_compute/core/operators/aiotasks.py` | Deprecate `fetch_async()` for result matrices; keep the module until both call sites move, then remove `AsyncLoop` |
| `procedural_compute/core/operators/__init__.py` | Drop `from .aiotasks import *` when `AsyncLoop` is removed |
| `procedural_compute/core/operators/compute.py` | Route `login`, `refresh`, `load_ids`, `get_or_create_project_and_task` through `cfd.meta` jobs |
| `procedural_compute/energy/operators/model.py` | No change in this plan; review once the core runner exists |
| `tests/test_jobs.py` (new) | State machine, ordering, cancellation, main-thread enforcement |
| `tests/test_transfer.py` (new) | Concurrency bound, progress, retries/backoff, cancel, skip-unchanged, size-threshold transport, partial failure |
| `tests/test_jobs_gateway.py` (new) | Fake `User` / local HTTP server end-to-end job |
| `tests/test_run_local.py` | Update for `upload(task)` and `wait=False`; add a `TaskBusy` test |
| `tests/test_transfer_bulk.py` (new) | Capability gating, bulk delete chunking, recursive list truncation, zip build and staged import |
| **Gateway repo** `compute-api-gateway-serverless` | Implement the routes and limits in `docs/BULK_FILE_OPS.md` (bulk delete, recursive listing, `usage_bytes`, upload-url/import, zip extraction, capabilities) |

`make.sh` zips `procedural_compute`, so the new package is packaged
automatically. `link.sh` symlinks the whole package for development.

---

## 7. Testing

### 7.1 Unit tests without Blender

`core/jobs` must import without `bpy`; only `main_queue.py` imports it,
lazily. Provide a fake `bpy` module in tests:

```python
fake_bpy = types.SimpleNamespace(
    app=types.SimpleNamespace(timers=FakeTimers()),
    data=types.SimpleNamespace(filepath="/tmp/test.blend"),
)
sys.modules["bpy"] = fake_bpy
```

Tests:

1. A job body runs on a non-main thread; any access to the fake
   `bpy` from that thread raises (instrument the fake).
2. `Wait(seconds)` parks the job and does not block the runner; advancing
   the fake clock resumes it.
3. `ctx.main()` enqueues; `pump_tick()` runs it on the main thread and
   returns the value.
4. A worker exception becomes `FAILED` with the message, and the next job
   still runs.
5. Cancellation during a wait ends the job in under one poll interval.
6. A stale `scene_epoch` rejects the main callback.
7. `_MainCall` timeout raises `BlenderUnresponsive`.
8. Deduplicate: two `submit()` calls with the same `dedupe_key` return
   one job.

### 7.2 Gateway contract tests

Reuse the `MagicMock` `User` pattern in `tests/test_run_local.py`, or a
small `http.server` that records requests:

- Assert the call order: project → task → config → PUTs → files-ready.
- Assert a `TaskBusy` path: non-terminal task → wait → requeue, with no
  control-thread sleep.
- Assert no submit retry after a simulated timeout on
  `POST /project/{pid}/task`.
- Assert token refresh happens on the clone and is merged back only by
  the main-thread apply step.
- **Every call is off the main thread:** patch `User.request` to record
  `threading.current_thread()` and drive each panel command; assert no
  call came from `main_thread()` (§4.7.1).

### 7.3 Transfer engine tests

`tests/test_transfer.py` with a fake `put_task_file` / `delete_task_file`:

1. **Concurrency bound:** with 100 items and `concurrency=4`, never more
   than 4 requests are in flight (record enter/exit timestamps).
2. **Progress:** `ctx.progress` receives monotonically increasing
   `done` and byte counts, with a final `done == total`.
3. **Retries:** a fake client fails twice with `503` then succeeds;
   assert the item succeeds and that backoff waited (fake clock).
4. **`Retry-After`** is honoured when the response carries it.
5. **Cancellation:** cancel after 10 of 100 items; assert 10–14 were
   attempted (bounded by in-flight), no new items are scheduled, and the
   job ends `CANCELLED`.
6. **Skip unchanged:** a pre-existing file with the same size and sha256
   is not re-sent.
7. **Size threshold:** an item over `FILE_SIZE_CAP_BYTES` uses the
   presigned path; one under it uses the direct `PUT`; both are asserted
   with a fake client, no large fixture.
8. **Partial failure:** 3 of 50 fail; the report says
   `done=47, failed=3` and the error names the paths.
9. **Delete idempotency:** a `404` counts as success and the job
   converges when run twice.

`tests/test_transfer_bulk.py` with a fake capability map:

10. **Gating:** with `file_bulk_delete: false`, deletes use the per-file
    loop; with `true`, exactly one bulk request is sent.
11. **Chunking:** 2,500 paths produce three `POST /file/delete` calls at
    the 1,000 limit, and a cancel between chunks stops further calls.
12. **Truncated tree:** `truncated: true` triggers the per-directory
    fallback and still returns every path.
13. **Zip contents:** the built archive's entry names equal the
    task-relative item paths, so extraction reproduces the tree.
14. **Zip fallback:** without `archive_upload`, the same items go through
    `upload_files`, and files over the cap go through
    `upload_url` + `import_staged`.
15. **Import failure:** a failed import leaves the job `FAILED` and the
    task not marked ready.

### 7.4 End-to-end with a fake pump

Drive a real script with a fake clock and a fake gateway:

```python
job = jobs.submit(...)
while job.state not in TERMINAL:
    pump.tick()          # runs main callbacks
    runner.tick(now)     # advances due jobs
```

This covers a complete VWT sequence (submit, upload, poll to COMPLETED,
apply) in milliseconds and with no Blender.

### 7.5 Optional headless Blender smoke test

Not in default CI, marked like the existing `docker` tests:

```
blender --background --factory-startup --python tests/blender/smoke_jobs.py
```

The script uses `jobs.run_blocking()` against a fake gateway and asserts
that a task id is applied to the scene. It verifies the `bpy` boundary
(no worker touches datablocks) without a display.

### 7.6 Manual acceptance in the VWT demo

1. Open `demos/Blender/VWT/VWT-demo.blend`.
2. Press **Run Wind Tunnel**. The button returns immediately; the panel
   shows `waiting for task`.
3. Navigate the viewport, edit an unrelated object, and save the file
   while it runs.
4. Close Blender. Confirm the task continues in the compute web UI.
5. Re-open the demo. The panel shows the task's current status without
   freezing; when it completes, **Load Probes** works.
6. Press **Cancel** during a run; the add-on stops following, the task
   continues, and no result objects are created.
7. With a large case (hundreds of surfaces or a wind tunnel with many
   angles), press **Upload Geometry**. The panel counts files and bytes;
   the viewport still responds; pressing the button again re-uploads only
   changed files.
8. Press **Clean Task** on that case. The panel counts deletes; Blender
   remains interactive; cancelling stops after the in-flight file and
   leaves the rest in place.
9. Watch the log: one summary line per 10%, not one line per file.

---

## 8. Migration phases

Each phase leaves the add-on working; no phase requires the next one.
Uploads and deletes are deliberately early because they are the requests
that block the UI longest on a large case.

**Gateway dependency.** The bulk routes live in the other repository
(`compute-api-gateway-serverless/docs/BULK_FILE_OPS.md`, phases G1–G5).
Every add-on phase below has a per-file fallback gated on
`GET /v1/meta/capabilities`, so the add-on is never blocked on a gateway
deploy; it just gets faster when the routes are present. The gateway work
can land in any order, but G1 (bulk delete), G2 (quota accounting) and G3
(upload-url/import) are the ones that change the numbers.

### Phase 0 — Foundation (no behaviour change)

- Add `core/jobs` with the runner, job model, main queue and settings
  snapshot.
- Add `core/jobs/transfer.py` with `upload_files`, `download_files`,
  `delete_paths`, `list_tree`, staged import and zip upload, plus its
  unit tests (§7.3).
- Add `current_user()` indirection, `User.clone()`, request timeouts and
  `upload_file()` transport selection (§4.7.4).
- Existing operators still call `launch_task()` synchronously.

**Acceptance:** all tests pass, including the transfer engine tests;
`AsyncLoop` and `threads.py` are unchanged; the add-on behaves exactly as
before in Blender.

### Phase 1 — Run pipeline and all uploads

- Extract `build_*_plan()` / `prepare_*()` for `upload_geometry`,
  `write_mesh_files`, `write_solver_files`, `run_mesh_pipeline`,
  `run_solver`, `run_wind_tunnel`, `run_wind_thresholds`.
- Route runs through `cfd.run`; add `wait=False` / `TaskBusy`.
- Split `upload_geometry`, `upload_separate_surfaces`, `upload_setset`,
  `upload_epw` and `upload_probe_points` into payload preparation plus a
  `cfd.upload` step.
- Add `capabilities.py` and route uploads through `upload_archive()`
  when `archive_upload` is advertised, with `upload_files()` as the
  fallback; send files over `FILE_SIZE_CAP_BYTES` through
  `upload_url()` + `import_staged()`.
- Move `ensure_case_task()` out of `upload_geometry` into the job.
- Add the Jobs box with file/byte progress and Cancel.

**Acceptance:** pressing any run or upload button returns immediately;
the gateway call order is unchanged (config → uploads → files-ready); a
second press does not submit a second task; uploading a 400-file case
uses **one** zip request when the gateway advertises `archive_upload`
(four calls: upload-url, PUT, import, files-ready) and falls back to
parallel `PUT`s otherwise; progress is visible and the UI responsive; a
repeated upload re-sends only changed files; an EPW over 10 MiB uploads
through the staged route.

### Phase 2 — Deletes and listings

- Move `clean_task`, `clean_processor_dirs` and `clean_mesh_files` into
  `cfd.clean` using `list_tree()` and `delete_paths()` (one bulk request
  where supported, chunked at 1,000 paths).
- Remove the `time.sleep(0.02)` delete loop from the main thread.
- Add a confirmation popup in the operator (the job stays
  non-interactive) and a "run is still active" guard.
- Show per-file progress and a deleted/failed summary.

**Acceptance:** cleaning a 4,000-file case issues four bulk requests (not
4,000) when the gateway advertises `file_bulk_delete`, leaves Blender
interactive, reports progress, can be cancelled between chunks, and
converges when repeated. No gateway call is made from the main thread
(§4.7.1 test).

### Phase 3 — Monitoring, probes and downloads

- Replace `probe_selected`'s `wait_for_task()` with an awaited step.
- Add `cfd.monitor` for an existing task; auto-load probes as a
  follow-on job when `auto_load_probes` is set.
- Migrate `load_probes` to `load_probes_script` using
  `download_files()`.
- Read local case folders (`local_task_dir()`) in the same job.

**Acceptance:** "Probe VWT" does not block; results still appear; the UI
stays responsive while hundreds of files download; cancelling mid-load
leaves the scene consistent.

### Phase 4 — Metadata, login and result matrices

- Route `login`, `refresh`, `load_ids` and
  `get_or_create_project_and_task` through `cfd.meta`.
- Replace `fetch_async()` with `load_probes_script`-style jobs for
  `load_field_result_matrices`; then remove `AsyncLoop`, the
  `RESPONSE_CACHE` and the `aiotasks` import.
- Add per-file progress to the matrix load.

**Acceptance:** no command path in the CFD panel performs gateway I/O on
the main thread; `aiotasks.AsyncLoop` is unused and removed.

### Phase 5 — Close / reload / cancel

- Persist the job marker, add `load_post` epoch handling and
  auto-monitor on load.
- Add `view.cancel_task()` and the optional "cancel on server" control.
- Add `atexit`/`unregister` cancellation.

**Acceptance:** close and reopen the VWT demo during a run; the panel
reattaches; save-as does not apply stale results; cancel works.

### Phase 6 — Optional MCP adapter

Only if `compute-runner/docs/BLENDER_MCP.md` is implemented:

- Add registry operations `compute_start_run`, `compute_job_status`,
  `compute_job_progress`, `compute_cancel_job`,
  `compute_begin_interactive` and `compute_end_interactive` that call
  `jobs.submit()`, `jobs.snapshot()` and `jobs.cancel()` and set the
  interactive lease (§4.15.4).
- Make our MCP server the coordinator between the two add-ons
  (§4.15.3, option E).
- Keep the MCP add-on as an external, pinned transport. Do not import or
  vendor it.
- Do not allow a model to start a billed run without the same credit
  confirmation the case tools already use.
- Optional, only if upstream accepts a hook: register the compute
  operations into the official add-on's dispatcher (option B) so MCP
  traffic uses one queue and one pump.

**Acceptance:** an external MCP client can start, observe progress and
cancel a job while the Blender UI stays interactive, using the same
runner as the buttons.

---

## 9. Risks and open questions

| Risk | Mitigation |
| --- | --- |
| A `bpy` access slips into worker code | Thread assertion in debug/dev builds; a fake-`bpy` test that fails on worker access; review every `prepare` boundary |
| A worker stalls forever on a socket | Finite `urlopen` timeouts on every request; job-level timeout |
| Main thread blocked by a modal dialog | `ctx.main()` timeout with `BlenderUnresponsive`; jobs keep running on the server; the apply is retried by the user |
| Too many jobs / pollers | One control thread; one job per kind per scene; backoff in `await_terminal` |
| Uploads/downloads block the control thread | `transfer.py` keeps them in a bounded pool and yields between completions, so the control thread stays responsive and other jobs still advance |
| Thousands of small requests trip the gateway | Bounded concurrency (default 4); retry `429`/`5xx` with backoff and `Retry-After`; skip unchanged files; summary logging |
| Large file exceeds `FILE_SIZE_CAP_BYTES` (10 MiB default) | Staged `file/upload-url` + `file/import` (§4.7.7); no cap in the data path, and the import is the commit point |
| A zip build is CPU-heavy in Python | Build on a worker with `ZIP_DEFLATED` level 1 and a spooled temp file; report `compressing n/N`; fall back to per-file if the job is cancelled |
| Gateway does not yet have the bulk routes | Capability handshake gates each feature; per-file fallback stays tested |
| Large archive exceeds the gateway's extraction budget | Gateway enforces `ARCHIVE_MAX_*` and returns `413`; the add-on splits the payload into per-file uploads on that error |
| Bulk delete removes too much | Explicit path list only (no globs), refuses the task root, requires `recursive: true`; confirmation popup stays in the operator |
| A single result file over 10 MiB cannot be downloaded | `GET /file/{path}` is capped like `PUT`; record it in the gateway's open questions (`BULK_FILE_OPS.md` §10) and do not attempt a download that will 400 |
| Task quota exceeded mid-upload | Prefer `resource`/quota errors to fail fast; report files uploaded so a retry resumes; surface the gateway message |
| Deleting while a run writes | `cfd.clean` checks the task status and refuses on a non-terminal run |
| Memory spike on a 100 MB EPW / 200 MB STL | Spool to a temp file in `prepare`; stream in the worker; never hold payloads as strings on the main thread |
| Cancelling mid-transfer leaves half a case | Uploads are idempotent and skip unchanged files, so a retry completes the set; deletes converge on repeat |
| Daemon threads terminated at exit | Keep worker code lock-free across I/O; cancel on `unregister`/`atexit`; the server run is unaffected |
| Scene changes while a job runs | `scene_epoch` rejection; conflict policy for task ids; apply on main only |
| Token expiry during a long run | Per-job `User` clone refreshes independently; merge tokens on completion |
| Double submit / duplicate billing | `wait=False` + `TaskBusy`; dedupe by kind/scene; no blind retry of `POST /project/{pid}/task` |
| Reloading a `.blend` while a run is active | `load_post` epoch, stale job cancel, explicit reattach |
| Third-party add-on version skew | Not a dependency; if the MCP adapter is built, pin a tested protocol range and fail clearly outside it |
| GPL contamination | No vendoring or importing of the MCP add-on; only documented protocol calls, if that bridge is ever built |
| Two pumps interleaving scene writes | Tick-atomic applies, name re-resolution, interactive lease, `stale_scene` failure (§4.15) |
| Official `execute_code` blocks the main thread | Both pumps stall; `ctx.main()` times out as `blender_unresponsive`; document and keep `execute_code` off the run path |
| `execute_code` bypasses the job runner | Our operators submit a job and return, even when invoked from `execute_code`; they share the dedupe key and the credit gate |

Open questions for the implementer and the product owner:

1. Should closing Blender cancel the server run when `run_local` is true?
   The plan says no (the runner is a separate service), but a user might
   expect the opposite.
2. Is `POST /v1/task/{id}/cancel` safe to expose from the add-on without
   a credit/teardown confirmation? The plan gates it behind a second
   confirmation.
3. Does the gateway support an `Idempotency-Key` on submit today? If not,
   `submit_unknown` remains a manual recovery path.
4. How long should terminal job rows remain visible? 10 minutes is a
   guess.
5. What concurrency default is safe for the gateway and EFS? Start at 4
   and measure; expose it as a preference.
6. Production `ARCHIVE_MAX_UNCOMPRESSED_BYTES` and whether the API Lambda
   needs more `/tmp`; both are gateway-side decisions in
   `BULK_FILE_OPS.md` §10.
7. Should the add-on zip **all** uploads or only sets above a threshold
   (e.g. more than 20 files or 50 MB)? Measure both once G4 lands.
8. Should "Upload Geometry" skip unchanged files by default (size only)
   or always re-send? The plan proposes size + optional sha256, with a
   "Force upload" toggle.
9. Do we expose raw progress for the zip phases in MCP job status, or only
   the aggregate? Start with the aggregate.
10. Is it worth proposing a command-registration hook upstream (option B
    in §4.15.3)? Only if users really run the official MCP server and ours
    at the same time; otherwise A + E is sufficient.

---

## 10. References

- Current blocking wait: [`../procedural_compute/core/utils/compute/view.py`](../procedural_compute/core/utils/compute/view.py) — `wait_until_finished` at line 293, `time.sleep` at 312, `launch_task` at 439.
- Blocking operator path: [`../procedural_compute/cfd/operators/compute.py`](../procedural_compute/cfd/operators/compute.py) — operator at 202, `run_wind_tunnel` at 385, `probe_selected` at 662, `wait_for_task` at 688, `load_probes` at 780.
- Existing thread helpers: [`../procedural_compute/core/utils/threads.py`](../procedural_compute/core/utils/threads.py) — `queue_fun` at 44, `put_item` at 33.
- Existing asyncio loop: [`../procedural_compute/core/operators/aiotasks.py`](../procedural_compute/core/operators/aiotasks.py) — `AsyncLoop` at 195, `fetch_async` at 130.
- Auth and request code: [`../procedural_compute/core/utils/compute/auth.py`](../procedural_compute/core/utils/compute/auth.py) — `_send` at 174 with no `timeout`, `User.request` at 257.
- Session sync: [`../procedural_compute/core/utils/secrets.py`](../procedural_compute/core/utils/secrets.py) — `sync_user` at 93.
- MCP bridge proposal: `compute-runner/docs/BLENDER_MCP.md`.
- Upstream MCP-for-Blender add-on, commit `7bb410676253997ff174edc08a460f7e49baeeea`: `BlenderMCPServer` at `addon.py:1391`, listener/backlog at 1542-1552, drain timer registration at 1559, `_drain_command_queue` at 1660 (drains every command), synchronous execution at 1684, `execute_command` at 1782, handler map at 1810-1830, `Scene.blendermcp_*` properties at 8491, operators `blendermcp.*` at 7659-8473. Licence: GPL-3.0-or-later.
- Gateway task cancel endpoint: `compute-api-gateway-serverless/docs/ARCHITECTURE.md` (`POST /task/{tid}/cancel`).
- Gateway file endpoints and limits: `compute-api-gateway-serverless/docs/ARCHITECTURE.md` — `PUT/GET/DELETE /task/{tid}/file/{path}` with `FILE_SIZE_CAP_BYTES` (default 10 MiB) and `TASK_QUOTA_BYTES` (default 1 GiB); `POST /task/{tid}/upload` presigned PUT (`src/gateway/paths/v1/upload.py`).
- Bulk routes, staged import and zip extraction: `compute-api-gateway-serverless/docs/BULK_FILE_OPS.md` — bulk delete §4.1, recursive listing §4.2, quota accounting §4.3, upload-url/import §4.4, zip upload §4.5, capabilities §4.7; route code in `src/gateway/paths/v1/task_files.py` (`POST /{tid}/file/delete`, `GET /{tid}/file?recursive=`) and `src/gateway/paths/v1/upload.py`.
- File helpers that the transfer engine wraps: [`../procedural_compute/core/utils/compute/view.py`](../procedural_compute/core/utils/compute/view.py) — `put_task_file` at 218, `get_task_file` at 225, `delete_task_file` at 229, `list_task_files` at 233, `list_task_tree` at 248.
- Gateway quota walk that makes per-file writes O(N): `src/gateway/paths/v1/task_files.py` — `_task_usage_bytes` at 139, `_validate_quota` at 169.
