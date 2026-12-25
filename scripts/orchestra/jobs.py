"""Detached runs, so no single call can block the orchestrator forever.

The deadlines in :mod:`orchestra.execution` bound how long a delegated agent
can misbehave, but while one is running the caller is inside that call. If the
orchestrator is itself an agent in a session, a thirty-minute block is
indistinguishable from a crash, and nothing it might do about the situation is
reachable.

Detaching removes that structurally: ``run --detach`` starts the work in its own
process and returns a job id immediately. ``jobs wait`` then polls with a
deadline *it* controls, so the worst case is a bounded wait and a clear status
rather than an open-ended block.

A job's whole life is one JSON file under ``.ai/jobs/``, written by the worker,
so progress survives the parent dying and can be read by anyone -- another
terminal, a later session, or a supervisor.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import activity, execution_launch, execution_tree, pipeline, worktrees
from . import config as config_mod
from . import workspace as ws

#: Terminal states. Anything else means the job is still supposed to be running.
FINISHED = ("succeeded", "failed", "cancelled", "abandoned")

#: The pid a cancel signalled, written before the signal (:func:`cancel`).
CANCEL_REQUESTED = "cancel_requested_pid"

#: The request token of the cancel that ended the job and reports it (:func:`cancel_reporting`).
CANCEL_ENDED_BY = "cancel_ended_by"

#: ``jobs wait`` returned with a job still running: a bounded wait ran out,
#: which is an outcome to report and wait again on, not a failure.
EXIT_STILL_RUNNING = 4

#: Placeholders the caller puts in the worker's argv for :func:`start` to fill
#: in. Both paths are built from the job id, so only this module can name them;
#: only the caller knows where on its own command line they may go, because
#: ``--extra`` is ``nargs=REMAINDER`` and swallows anything after it. Appending
#: them here instead is how the worker came to be handed its prompt path and
#: its job path as provider arguments, claiming nothing and reading nothing.
PROMPT_FILE = "{prompt_file}"
JOB_FILE = "{job_file}"
#: The prompt a resumed architect run sends, copied like the fresh one so the
#: worker reads what the parent checked, not the file as it is later.
RESUME_PROMPT_FILE = "{resume_prompt_file}"

#: How long a job recorded without a pid still counts as starting: see
#: :func:`may_still_run`.
STARTING_GRACE_SECONDS = 300


def jobs_dir(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.dir, "jobs")


def job_path(workspace: ws.Workspace, job_id: str) -> str:
    return os.path.join(jobs_dir(workspace), "%s.json" % job_id)


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _containers_of(root: str) -> List[str]:
    """The containers ``root`` may keep jobs in: its default ``.ai``, then its configured one."""
    found = [ws.Workspace(root).container]
    try:
        configured = config_mod.load(root, validate_result=False).workspace_dir(root)
    except Exception:  # an unreadable config leaves only the default
        return found
    if isinstance(configured, str) and configured:
        found.append(os.path.abspath(configured))
    return found


def workspace_of(job_file: str, job: Dict[str, Any], root: str) -> Optional[ws.Workspace]:
    """The workspace of ``root`` that ``job_file`` is a job of, or None.

    The container is never taken on the record's word: it has to be one
    ``root`` itself has, its default ``.ai`` or the ``workspace.dir`` its
    configuration resolves to (:func:`_containers_of`). A record that names
    another container, as a job of another repository does, is refused, and
    so is one without a container (written before it was kept) when its file
    is not in such a container. A record without a container is tried in
    each of them. The workflow is the recorded one, or for an old record the
    one its directory names. Only ``<id>.json`` directly in that workspace's
    :func:`jobs_dir`, with the id the record holds, is a job of it.
    """
    if not job_file or not job_file.endswith(".json"):
        return None
    if os.path.basename(job_file) != "%s.json" % job.get("id"):
        return None
    directory = os.path.dirname(os.path.abspath(job_file))
    allowed = _containers_of(root)
    container = job.get("container")
    if container is None:
        for each in allowed:
            found = _workspace_in(directory, job, root, each)
            if found is not None:
                return found
        return None
    if not isinstance(container, str) or not os.path.isabs(container):
        return None
    if not any(_same_path(container, each) for each in allowed):
        return None
    return _workspace_in(directory, job, root, container)


def _workspace_in(directory: str, job: Dict[str, Any], root: str, container: str) -> Optional[ws.Workspace]:
    """The workspace of ``root`` in ``container`` whose jobs directory is ``directory``, or None."""
    workflow = job.get("workflow")
    if workflow is None:
        parent = os.path.dirname(directory)
        in_workflows = _same_path(os.path.dirname(parent), os.path.join(container, ws.WORKFLOWS))
        workflow = os.path.basename(parent) if in_workflows else ""
    if not isinstance(workflow, str) or workflow in (".", "..") or os.path.basename(workflow) != workflow:
        return None
    candidate = ws.Workspace(root, container, workflow)
    return candidate if _same_path(directory, jobs_dir(candidate)) else None


def placement_refusal(root: str, cwd: Any, worktree: Any) -> str:
    """Why a job may not run in ``cwd``, or "" when it may.

    ``cwd`` must be absolute -- a relative one would be read against whatever
    directory the worker started in -- and be ``root`` or the job's
    ``worktree``, which must sit below this repository's units directory.
    :func:`start` raises on it before anything is spawned, and the worker
    refuses a record that breaks it.
    """
    allowed: List[str] = [root]
    if isinstance(worktree, str) and worktree:
        if not _in_units_dir(worktree, root):
            return "the job's worktree %s is not under %s, where this repository's units are made" % (
                worktree,
                worktrees.units_dir(root),
            )
        allowed.append(worktree)
    absolute = isinstance(cwd, str) and os.path.isabs(cwd)
    if not absolute or not any(_same_path(str(cwd), place) for place in allowed):
        return "the job's cwd is neither the workspace root nor the job's worktree"
    return ""


def _in_units_dir(path: str, root: str) -> bool:
    """Whether ``path`` resolves to a directory below the units directory of ``root``."""
    base = os.path.normcase(os.path.realpath(worktrees.units_dir(root)))
    real = os.path.normcase(os.path.realpath(path))
    try:
        return real != base and os.path.commonpath([real, base]) == base
    except ValueError:  # another drive
        return False


def stop_note_path(job_file: str) -> str:
    """Where a worker stopped by SIGTERM names a CLI group it could not end."""
    return os.path.splitext(job_file)[0] + ".stop"


def activity_path(job_file: str) -> str:
    """Where a worker keeps the tool lines of its run (see :mod:`orchestra.activity`)."""
    return os.path.splitext(job_file)[0] + ".activity"


def read_activity(
    workspace: ws.Workspace,
    job: Dict[str, Any],
    since: int = 0,
    latest: int = 10,
    quiet_notice_seconds: int = 0,
) -> Optional[Dict[str, Any]]:
    """The job's activity as ``jobs show/wait --json`` reports it, or None
    when the job has no activity file.

    ``quiet_seconds`` is how long the running job has shown no new tool line,
    None once it has finished: from the last line's wall-clock ``t``, else
    from its ``s`` for a file written before ``t`` existed, else the whole
    run when no line has come yet. ``may_be_stuck`` says it has reached
    ``quiet_notice_seconds``, which 0 turns off.
    """
    act = activity.read(activity_path(job_path(workspace, str(job.get("id")))), since, latest)
    if act is None:
        return None
    last_at = act.pop("last_at")
    last_s = act.pop("last_s")
    elapsed = elapsed_seconds(job)
    act["elapsed_seconds"] = elapsed
    quiet: Optional[int] = None
    if job.get("status") not in FINISHED:
        if last_at is not None:
            quiet = max(int(time.time() - last_at), 0)
        elif last_s is not None and elapsed is not None:
            quiet = max(int(elapsed - last_s), 0)
        else:
            quiet = elapsed
    act["quiet_seconds"] = quiet
    act["may_be_stuck"] = quiet_notice_seconds > 0 and quiet is not None and quiet >= quiet_notice_seconds
    return act


def elapsed_seconds(job: Dict[str, Any]) -> Optional[int]:
    """Seconds since the worker claimed the job (or it was started), up to
    when it finished or now; None when neither time can be read."""
    begun = ws.epoch_of(job.get("claimed_at"))
    if begun is None:
        begun = ws.epoch_of(job.get("started_at"))
    if begun is None:
        return None
    end = ws.epoch_of(job.get("finished_at")) if job.get("finished_at") else time.time()
    if end is None:
        return None
    return max(int(end - begun), 0)


def output_path(workspace: ws.Workspace, job_id: str) -> str:
    return os.path.join(jobs_dir(workspace), "%s.out" % job_id)


def _plain_id(job_id: str) -> bool:
    """Whether ``job_id`` is one path step: no separator, drive, NUL, ``.`` or ``..``."""
    if not job_id or job_id in (".", "..") or os.path.basename(job_id) != job_id:
        return False
    return not any(sep in job_id for sep in ("/", "\\", ":", "\0"))


def checked_output(workspace: ws.Workspace, job: Dict[str, Any]) -> Optional[str]:
    """The job's own output file when its record may be trusted to name it; None when not.

    The job record is a file in the repository, which a role can write: its
    ``output_file`` is never opened as it stands. The path is built again
    from the job's id (one path step), must be the one recorded, and must
    resolve, links followed, directly inside this workspace's own jobs
    directory -- which must itself resolve to ``jobs`` in the real workspace
    directory, so a ``jobs`` replaced by a link to elsewhere is refused too.
    Every reader of a job's output asks this (:func:`read_output`).
    """
    job_id = str(job.get("id") or "")
    if not _plain_id(job_id):
        return None
    expected = output_path(workspace, job_id)
    recorded = str(job.get("output_file") or "")
    # Compared resolved: the record and this reader may spell the workspace
    # differently (macOS /var and /private/var, a Windows 8.3 name).
    if os.path.normcase(os.path.realpath(recorded)) != os.path.normcase(os.path.realpath(expected)):
        return None
    real_dir = os.path.normcase(os.path.realpath(jobs_dir(workspace)))
    own_dir = os.path.normcase(os.path.join(os.path.realpath(workspace.dir), "jobs"))
    if real_dir != own_dir:
        return None
    if os.path.dirname(os.path.normcase(os.path.realpath(expected))) != real_dir:
        return None
    return expected


def read_output(workspace: ws.Workspace, job: Dict[str, Any]) -> Optional[str]:
    """A job's output: "" when the record names none or it is not there yet; None when refused.

    Refused by :func:`checked_output`, or by what the one open finds
    (:func:`_read_own_output`): the check of the path and the read are not
    two steps a swapped file could slip between.
    """
    if not job.get("output_file"):
        return ""
    path = checked_output(workspace, job)
    return None if path is None else _read_own_output(path)


#: Opens of an output file a refused open is retried for (a rename in progress on Windows).
_OPEN_ATTEMPTS = 6


def _read_own_output(path: str) -> Optional[str]:
    """The text of the output file at ``path``, read from one open; None when it is not one.

    Opened without following a link where the platform can (``O_NOFOLLOW``)
    and without blocking on a FIFO, then judged by the handle itself: a
    regular file with one link only -- a hard link to a file elsewhere passes
    every check of its path -- and the very file the path names now, not a
    link, so a swap after :func:`checked_output` looked is refused too. ""
    when there is no file yet.
    """
    flags = (
        os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    fd = -1
    for attempt in range(_OPEN_ATTEMPTS):
        try:
            fd = os.open(path, flags)
            break
        except FileNotFoundError:
            return ""
        except PermissionError:
            # On Windows, usually the worker's rename of the file in progress.
            if attempt == _OPEN_ATTEMPTS - 1:
                return None
            time.sleep(0.02 * (attempt + 1))
        except OSError:  # a link under O_NOFOLLOW, a directory
            return None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            return None
        try:
            named = os.lstat(path)
        except OSError:
            return None
        if stat.S_ISLNK(named.st_mode) or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
            return None
        chunks: List[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="replace")


def new_job_id(stage: str) -> str:
    """A readable, unique id.

    The random tail matters: a timestamp alone collides when two runs start in
    the same millisecond, and two jobs sharing a file would overwrite each
    other's status.
    """
    return "%s-%s-%s" % (stage, time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])


def write_job(workspace: ws.Workspace, job: Dict[str, Any]) -> None:
    os.makedirs(jobs_dir(workspace), exist_ok=True)
    ws.write_json(job_path(workspace, str(job["id"])), job)


def read_job(workspace: ws.Workspace, job_id: str) -> Optional[Dict[str, Any]]:
    job = ws.read_json(job_path(workspace, job_id), None)
    if not isinstance(job, dict):
        return None
    return _reconcile(workspace, job)


def list_jobs(workspace: ws.Workspace) -> List[Dict[str, Any]]:
    found = []
    for path in ws.list_files(jobs_dir(workspace), ".json"):
        job = ws.read_json(path, None)
        if isinstance(job, dict):
            found.append(_reconcile(workspace, job))
    found.sort(key=lambda job: str(job.get("started_at") or ""), reverse=True)
    return found


def _reconcile(workspace: ws.Workspace, job: Dict[str, Any]) -> Dict[str, Any]:
    """Notice a worker that died without writing its outcome.

    Without this a killed worker leaves a job that claims to be running for
    ever, which is precisely the silent stall this module is meant to remove.
    """
    if job.get("status") in FINISHED:
        return job
    pid = int(job.get("pid") or 0)
    if pid and _worker_alive(pid, job) is False:

        def abandoned(current: Dict[str, Any]) -> None:
            # Read again under the lock: the worker may have written its
            # outcome after ``job`` was read and then exited, and that outcome
            # stands. A different pid is a worker this check never looked at.
            if current.get("status") in FINISHED or int(current.get("pid") or 0) != pid:
                return
            if current.get(CANCEL_REQUESTED) == pid:
                # A cancel signalled this worker and did not get to record
                # it (it was itself stopped, say): the job was cancelled.
                current["status"] = "cancelled"
                current["error"] = "cancelled by request; the canceller recorded no end"
            else:
                current["status"] = "abandoned"
                current["error"] = "the worker process (pid %d) is gone and recorded no outcome" % pid
            current["finished_at"] = ws.utcnow()

        job = update(job_path(workspace, str(job["id"])), abandoned, default=job)
    return job


def may_still_run(record: Dict[str, Any], now: Optional[float] = None) -> bool:
    """Whether a record with a ``status``, ``pid``, ``pid_started`` and
    ``started_at`` may still have a process writing for it.

    A job, or another kind of record that keeps a pid, such as a unit run in
    the foreground. A pid is answered by :func:`_worker_alive`: only a
    process known to be gone ends it. A record with no pid is a job
    :func:`start` has not yet seen spawn. That takes moments, so one left
    like that for :data:`STARTING_GRACE_SECONDS` is a start that crashed part
    way, and nothing will ever run for it.
    """
    if record.get("status") in FINISHED:
        return False
    pid = record.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return _worker_alive(pid, record) is not False
    begun = ws.epoch_of(record.get("started_at"))
    if begun is None:
        return False
    return (time.time() if now is None else now) - begun < STARTING_GRACE_SECONDS


def _worker_alive(pid: int, job: Dict[str, Any]) -> Optional[bool]:
    """Whether ``pid`` is the job's worker and still running; None when it is
    running but nothing recorded says whose it is.

    A pid is reused once its process is gone, and a worker that vanished
    without a word -- with a reboot, say -- leaves one that may be anyone's.
    So the pid is checked against the start time recorded with it, and a
    different start is a different process: the worker is gone. A record
    without one (written before it was kept, or on macOS, where none can be
    read) is None, and so is a live pid whose start cannot be read now (on
    Windows, when opening the process is denied).
    """
    if not execution_tree.pid_alive(pid):
        return False
    started = job.get("pid_started")
    if not started:
        return None
    now = execution_tree.process_started(pid)
    if now is None:
        return None
    return now == started


def _record_pid(job: Dict[str, Any], pid: int, started: Optional[str]) -> None:
    job["pid"] = pid
    # Never left behind from an earlier pid: it would vouch for the wrong one.
    if started:
        job["pid_started"] = started
    else:
        job.pop("pid_started", None)


def start(
    workspace: ws.Workspace,
    stage: str,
    argv: Sequence[str],
    prompt: str = "",
    timeout: Optional[float] = None,
    resume_prompt: Optional[str] = None,
    force: bool = False,
    unit: str = "",
    worktree: Optional[str] = None,
    cwd: Optional[str] = None,
    record: Optional[Dict[str, Any]] = None,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Spawn ``argv`` as a detached worker and return the job record.

    ``job_id`` is one :func:`new_job_id` made for ``stage`` that the caller
    recorded before the job's files exist (a batch's, in the home); a new
    one when None.

    ``record`` holds keys the caller adds to the job (a stage worker's
    ``stage_run``), written with the record before the worker is spawned, so
    the worker never reads a job without them. They cannot replace a key
    this function writes.

    ``force`` is whether the user passed ``--force``: the worker is always
    started with it, so it cannot tell from its own argv. ``unit`` and
    ``worktree`` are the work unit it runs and where (None: in place), kept so
    ``jobs cancel`` can remove the worktree. ``cwd`` is where the worker runs
    its provider, recorded as an absolute path (the workspace root when unset)
    so the worker is bound to the directory its job names: ``ValueError``
    when it is neither the root nor the worktree (:func:`placement_refusal`).
    The workspace's container and workflow are recorded too, so the worker
    finds the workspace its job file is in (:func:`workspace_of`).
    """
    # Checked here because a placeholder the caller forgot is otherwise
    # invisible until the worker is already gone: it would run with no prompt
    # and no job to claim, and be reported as abandoned.
    missing = [name for name in (PROMPT_FILE, JOB_FILE) if name not in argv]
    if missing:
        raise ValueError(
            "the worker argv must carry %s and %s for start() to fill in; missing: %s"
            % (PROMPT_FILE, JOB_FILE, ", ".join(missing))
        )
    if (resume_prompt is not None) != (RESUME_PROMPT_FILE in argv):
        raise ValueError("%s and resume_prompt go together, or not at all" % RESUME_PROMPT_FILE)
    run_in = os.path.abspath(cwd if cwd is not None else workspace.root)
    refused = placement_refusal(workspace.root, run_in, worktree if unit else None)
    if refused:
        raise ValueError(refused)
    # ensure() leaves the 2.0 marker in a workflow directory made here first.
    workspace.ensure()
    os.makedirs(jobs_dir(workspace), exist_ok=True)
    if job_id is None:
        job_id = new_job_id(stage)
    elif os.path.lexists(job_path(workspace, job_id)):
        raise ValueError("job %s already exists" % job_id)
    prompt_file = os.path.join(jobs_dir(workspace), "%s.prompt" % job_id)
    ws.write_text(prompt_file, prompt)
    filled = {PROMPT_FILE: prompt_file, JOB_FILE: job_path(workspace, job_id)}
    resume_prompt_file = None
    if resume_prompt is not None:
        resume_prompt_file = os.path.join(jobs_dir(workspace), "%s.resume-prompt" % job_id)
        ws.write_text(resume_prompt_file, resume_prompt)
        filled[RESUME_PROMPT_FILE] = resume_prompt_file
    argv = [filled.get(arg, arg) for arg in argv]

    job = {
        "id": job_id,
        "stage": stage,
        "status": "starting",
        "started_at": ws.utcnow(),
        "command": list(argv),
        "timeout_seconds": timeout,
        # The id is new, so there is no output yet to read.
        "output": "",
        "prompt_file": prompt_file,
        "output_file": output_path(workspace, job_id),
        "force": bool(force),
        "cwd": run_in,
        "container": workspace.container,
        "workflow": workspace.workflow,
    }
    if resume_prompt_file is not None:
        job["resume_prompt_file"] = resume_prompt_file
    if unit:
        job["unit"] = unit
        job["worktree"] = worktree
    for key, value in (record or {}).items():
        job.setdefault(key, value)
    write_job(workspace, job)

    # The worker is this same CLI, re-entered with --job-file. Its stdio goes
    # nowhere: everything it wants to say goes into the job file instead, so
    # nothing depends on a parent staying alive to read a pipe.
    command = [sys.executable, entry_point(), *argv]
    try:
        proc = subprocess.Popen(
            command,
            cwd=workspace.root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **execution_launch.spawn_kwargs(),
        )
    except OSError as exc:
        job["status"] = "failed"
        job["error"] = "could not start the worker: %s" % exc
        job["finished_at"] = ws.utcnow()
        write_job(workspace, job)
        return job
    started = execution_tree.process_started(proc.pid)

    def spawned(current: Dict[str, Any]) -> None:
        # Merged into what is on disk, not written over it: a fast worker can
        # already have claimed the job or finished it, and none of that may be
        # put back to how it looked before the spawn.
        if "pid" not in current:
            _record_pid(current, proc.pid, started)
        if current.get("status") == "starting":
            current["status"] = "running"

    return update(job_path(workspace, job_id), spawned, default=job)


def entry_point() -> str:
    """The CLI script a worker, or a ``drive`` step's foreground, is started as (``dev_orchestra2.py``)."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dev_orchestra2.py")


# --------------------------------------------------------------------------- deadlines and exits

#: The job key a detached 2.0 stage records its whole-job bound under (``stages_design.job_seconds``);
#: ``timeout_seconds`` stays the run timeout a single-run worker enforces.
DEADLINE_KEY = "deadline_seconds"

#: The seats a job that records no bound is assumed to run one after another: its seat and one fallback.
SEATS_ASSUMED = 2

#: Added to a job's deadline: the stage's own work around its runs.
DEADLINE_SLACK_SECONDS = 600.0

#: The longest run deadline assumed when the configuration cannot say.
FALLBACK_RUN_SECONDS = 3600.0


def _positive(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def job_deadline(loaded: Any, job: Dict[str, Any]) -> float:
    """Seconds from a job's start after which it is past its deadline.

    The job's own :data:`DEADLINE_KEY` when it has one: a 2.0 stage's
    ``--detach`` records the bound of every run it may make in series
    (``stages_design.job_seconds``). A single-run job's ``timeout_seconds``
    is the run timeout its worker enforces: that plus
    :data:`DEADLINE_SLACK_SECONDS`, so the wait outlasts the run being ended.
    A job with neither gets a bound from its stage's run deadline
    (``pipeline.run_seconds``; :data:`FALLBACK_RUN_SECONDS` for a stage that
    names none or a configuration that cannot say), times
    ``pipeline.RUNS_PER_SEAT`` and :data:`SEATS_ASSUMED`, plus the slack.
    """
    given = _positive(job.get(DEADLINE_KEY))
    if given is not None:
        return given
    run = _positive(job.get("timeout_seconds"))
    if run is not None:
        return run + DEADLINE_SLACK_SECONDS
    found = job.get("stage_run")
    stage_run: Dict[str, Any] = found if isinstance(found, dict) else {}
    stage = str(stage_run.get("stage") or job.get("stage") or "")
    try:
        base = pipeline.run_seconds(loaded, stage)
    except Exception:  # a configuration that cannot say gives the longest writing deadline we know
        base = None
    if base is None:
        base = FALLBACK_RUN_SECONDS
    return base * pipeline.RUNS_PER_SEAT * SEATS_ASSUMED + DEADLINE_SLACK_SECONDS


def remaining_seconds(loaded: Any, job: Dict[str, Any]) -> float:
    """How long until ``job`` is past :func:`job_deadline`; 0.0 once it is."""
    elapsed = elapsed_seconds(dict(job)) or 0
    return max(job_deadline(loaded, job) - float(elapsed), 0.0)


def job_exit(job: Dict[str, Any]) -> int:
    """The exit ``jobs wait`` (and a ``drive`` step) gives for one job.

    :data:`EXIT_STILL_RUNNING` while it runs, else its ``stage_exit``, else 0
    (succeeded) or 1.
    """
    if job.get("waited_out") or job.get("status") not in FINISHED:
        return EXIT_STILL_RUNNING
    code = job.get("stage_exit")
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    if job.get("output_written") is False:
        return 1
    return 0 if job.get("status") == "succeeded" else 1


#: The longest a wait sleeps between polls while ``until`` watches the jobs:
#: a ``--poll`` longer than this would otherwise hold back the check ``until``
#: makes -- the stuck notice -- until the next poll, or the deadline.
UNTIL_POLL_SECONDS = 10.0


def _poll_step(poll: float, until: Optional[Callable[[Dict[str, Any]], bool]], deadline: float) -> float:
    """How long to sleep before the next poll.

    ``poll``, capped while ``until`` watches, and never past the deadline.
    """
    step = poll if until is None else min(poll, UNTIL_POLL_SECONDS)
    return min(step, max(deadline - time.monotonic(), 0.01))


def wait(
    workspace: ws.Workspace,
    job_id: str,
    timeout: float = 60.0,
    poll: float = 1.0,
    until: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> Dict[str, Any]:
    """Wait for a job, but never longer than ``timeout``.

    Returning while the job is still running is a normal outcome, not an error:
    the caller gets a bounded wait and can decide what to do next. ``until``,
    asked of the running job at each poll, ends the wait early the same way:
    true returns the job marked ``waited_out``.
    """
    deadline = time.monotonic() + timeout
    while True:
        job = read_job(workspace, job_id) or {"id": job_id, "status": "unknown"}
        if job.get("status") in FINISHED:
            return job
        if time.monotonic() >= deadline or (until is not None and until(job)):
            job = dict(job)
            job["waited_out"] = True
            return job
        time.sleep(_poll_step(poll, until, deadline))


def wait_many(
    workspace: ws.Workspace,
    job_ids: Sequence[str],
    any_: bool = False,
    timeout: float = 60.0,
    poll: float = 1.0,
    until: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> List[Dict[str, Any]]:
    """Wait for every job of ``job_ids``, or with ``any_`` for the first to finish.

    Never longer than ``timeout``. Each job is returned as :func:`wait`
    returns one: a job still running when the deadline came is marked
    ``waited_out``. ``until`` true for any running job ends the wait as the
    deadline would.
    """
    deadline = time.monotonic() + timeout
    while True:
        found = [read_job(workspace, job_id) or {"id": job_id, "status": "unknown"} for job_id in job_ids]
        done = [job for job in found if job.get("status") in FINISHED]
        if done and (any_ or len(done) == len(found)):
            return found
        # Every running job is asked, not only until the first true: a closure
        # that remembers what it saw must see each job at each poll.
        hit = until is not None and any([until(job) for job in found if job.get("status") not in FINISHED])  # noqa: C419
        if hit or time.monotonic() >= deadline:
            return [job if job.get("status") in FINISHED else dict(job, waited_out=True) for job in found]
        time.sleep(_poll_step(poll, until, deadline))


def cancel(workspace: ws.Workspace, job_id: str) -> Dict[str, Any]:
    return cancel_reporting(workspace, job_id)[0]


def cancel_reporting(workspace: ws.Workspace, job_id: str) -> Tuple[Dict[str, Any], bool]:
    """:func:`cancel`, and whether this call is what ended the job as ``cancelled``.

    False for a job already finished (cancelled earlier included), one whose
    worker could not be confirmed stopped, and one that finished on its own
    before the cancel reached it.
    """
    job = read_job(workspace, job_id)
    if job is None:
        raise KeyError(job_id)
    if job.get("status") in FINISHED:
        return job, False
    pid = int(job.get("pid") or 0)
    alive = _worker_alive(pid, job) if pid else False
    killed = False
    if alive is not False:

        def requested(current: Dict[str, Any]) -> None:
            # Before the signal, under the lock: whoever reads the job once
            # this pid is gone knows a cancel ended it, even when the
            # canceller is stopped before it writes ``cancelled`` itself.
            if current.get("status") not in FINISHED and int(current.get("pid") or 0) == pid:
                current[CANCEL_REQUESTED] = pid

        update(job_path(workspace, job_id), requested, default=job)
        killed = execution_tree.kill_tree(pid, execution_tree.KILL_GRACE_SECONDS, verified=alive is True)
    if not killed and alive is not False and execution_tree.pid_alive(pid):
        # The pid is still there and was not confirmed stopped, and nothing
        # says it is someone else's: the worker may be running, so the job is
        # not finished. Leaving it as it is keeps what reads it (``workflow
        # remove``) from taking it for done.

        def withdrawn(current: Dict[str, Any]) -> None:
            # The request did not end the worker: left on the record, a later
            # death of its own would read as this cancel's.
            if (
                current.get("status") not in FINISHED
                and int(current.get("pid") or 0) == pid
                and current.get(CANCEL_REQUESTED) == pid
            ):
                del current[CANCEL_REQUESTED]

        update(job_path(workspace, job_id), withdrawn, default=job)
        job = dict(job)
        if alive is True:
            job["not_stopped"] = (
                "pid %d, the worker, was not confirmed stopped and may still be running" % pid
            )
        else:
            job["not_stopped"] = (
                "pid %d was not stopped: it may no longer be the worker, which may still be running" % pid
            )
        return job, False
    error = "cancelled by request%s" % ("" if killed else " (the worker may still be running)")
    # Written by the worker's SIGTERM handler before it exited, so it is there
    # by now when the kill was confirmed.
    left = _read_stop_note(stop_note_path(job_path(workspace, job_id)))
    if left:
        error += "; %s" % "; ".join(left)

    def cancelled(current: Dict[str, Any]) -> None:
        # Read again under the lock: a worker that finished before the kill
        # reached it has written its outcome, and that outcome stands. A
        # ``cancelled`` a reader wrote from a cancel request (it ran between
        # the kill and this write) is a cancel's end, which the first cancel
        # to get here claims: its error and the worker's stop notes replace
        # the reader's generic one. Two cancels of one job overlapping both
        # get here; only the one whose token is written reports the end.
        if current.get(CANCEL_ENDED_BY):
            return
        by_request = (
            current.get("status") == "cancelled"
            and int(current.get("pid") or 0) == pid
            and current.get(CANCEL_REQUESTED) == pid
        )
        if current.get("status") in FINISHED and not by_request:
            return
        current["status"] = "cancelled"
        if not by_request:
            current["finished_at"] = ws.utcnow()
        current["error"] = error
        current[CANCEL_ENDED_BY] = request
        ended.append(True)

    request = uuid.uuid4().hex
    ended: List[bool] = []
    return update(job_path(workspace, job_id), cancelled, default=job), bool(ended)


def _read_stop_note(path: str) -> List[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    return [line.strip().removeprefix("warning: ") for line in lines if line.strip()]


# --------------------------------------------------------------------------- worker side


def update(
    job_file: str,
    change: Callable[[Dict[str, Any]], None],
    default: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Apply ``change`` to the job record on disk, under the job's lock.

    The parent and its worker both write the one file, and each used to read
    it, edit its copy and write the copy back -- so whichever wrote second
    undid the other. ``default`` stands in for a record that is not there.
    A ``change`` that raises leaves the file as it was: the write follows it,
    and the exception reaches the caller.
    """
    with ws.file_lock(job_file):
        job = ws.read_json(job_file, None)
        if not isinstance(job, dict):
            job = dict(default or {})
        change(job)
        ws.write_json(job_file, job)
    return job


class ClaimRefused(Exception):
    """The job is not the worker's to run, and why; the record was left as it was."""


def claim(job_file: str) -> Dict[str, Any]:
    """Called by the worker: record that it owns this job.

    Decided under the job's lock, so a job cancelled or finished since the
    worker read it is not put back to running, and of two workers started
    for one job the second does not run it too: :class:`ClaimRefused` when the
    job has finished, or when another worker that is still alive claimed it.
    The pid the parent recorded at the spawn is no claim: on Windows it can be
    a launcher in front of the worker.
    """

    me = os.getpid()
    started = execution_tree.process_started(me)

    def claimed(job: Dict[str, Any]) -> None:
        # Raising here leaves the record as it was: a refused claim writes nothing.
        why = _not_mine(job, me)
        if why:
            raise ClaimRefused(why)
        _record_pid(job, me, started)
        job["status"] = "running"
        job["claimed_at"] = ws.utcnow()

    return update(job_file, claimed)


def _not_mine(job: Dict[str, Any], me: int) -> str:
    """Why the worker ``me`` may not write this record as its own, or "".

    A finished job, or one another worker claimed and is still alive running.
    """
    if job.get("status") in FINISHED:
        return "the job has already finished (%s)" % job.get("status")
    holder = job.get("pid")
    if (
        isinstance(holder, int)
        and not isinstance(holder, bool)
        and holder != me
        and job.get("claimed_at")
        and execution_tree.pid_alive(holder)
    ):
        return "worker pid %d already holds the job" % holder
    return ""


def refuse(job_file: str, error: str, detail: Optional[Dict[str, Any]] = None) -> str:
    """Called by a worker that will not run its job: mark it failed, or say why not.

    Decided under the job's lock, as :func:`claim` is: a job that finished
    since the worker read it, or that another live worker holds, is left as
    it is, and the reason is returned. "" once the job is marked failed.
    ``detail`` is added to the record with the failure (a stage worker's
    ``stage_exit``), under the same lock.
    """

    def refused(job: Dict[str, Any]) -> None:
        why = _not_mine(job, os.getpid())
        if why:
            raise ClaimRefused(why)
        job["status"] = "failed"
        job["finished_at"] = ws.utcnow()
        job["error"] = error
        job.update(detail or {})

    try:
        update(job_file, refused)
    except ClaimRefused as exc:
        return str(exc)
    return ""


def user_forced(job_file: str) -> bool:
    """Called by the worker: whether the user passed ``--force``, which its own argv cannot say."""
    job = ws.read_json(job_file, {})
    return isinstance(job, dict) and bool(job.get("force"))


#: What a finished job's record says when its output was not written.
OUTPUT_REFUSED = "the output was not written: the job record no longer names the job's own output file"


def finish(
    job_file: str,
    status: str,
    output: str = "",
    error: str = "",
    detail: Optional[Dict[str, Any]] = None,
    *,
    workspace: ws.Workspace,
) -> None:
    """Called by the worker: record the outcome, whatever happened.

    ``workspace`` is the one the worker checked the job file against. The
    output goes only where :func:`checked_output` says, judged on the record
    as it is now, under the lock: the record is a file a role running during
    the job can write, and the path it named at the start is no promise about
    the path it names at the end. A record that no longer names the job's own
    output file keeps its status, gets :data:`OUTPUT_REFUSED` as (or added to)
    its error, and nothing is written.
    """

    def finished(job: Dict[str, Any]) -> None:
        job["status"] = status
        job["finished_at"] = ws.utcnow()
        said = error
        if detail:
            job.update(detail)
        if output:
            target = checked_output(workspace, job)
            if target is None:
                said = "%s; %s" % (said, OUTPUT_REFUSED) if said else OUTPUT_REFUSED
            else:
                ws.write_text(target, output)
        if said:
            job["error"] = said

    update(job_file, finished)


def render(job: Dict[str, Any], act: Optional[Dict[str, Any]] = None, several: bool = False) -> str:
    """A job as text. ``act`` is what :func:`read_activity` returned for it;
    without one a finished job reads exactly as it did before activity.
    ``several``: one of several jobs waited for, whose ``next:`` names only
    its own cursor, as ``--since ID=N``."""
    running = job.get("status") not in FINISHED
    lines = [
        "%s  %s" % (job.get("id"), str(job.get("status", "?")).upper()),
        "  stage:    %s" % job.get("stage"),
        "  started:  %s" % job.get("started_at"),
    ]
    if job.get("unit"):
        lines.append("  unit:     %s (%s)" % (job["unit"], job.get("worktree") or "in place"))
    if running:
        elapsed = elapsed_seconds(job)
        if elapsed is not None:
            lines.append("  elapsed:  %s" % activity.duration(elapsed))
    if job.get("finished_at"):
        lines.append("  finished: %s" % job["finished_at"])
    if job.get("pid"):
        lines.append("  pid:      %s" % job["pid"])
    if job.get("error"):
        lines.append("  error:    %s" % job["error"])
    if job.get("output_file") and os.path.isfile(str(job["output_file"])):
        lines.append("  output:   %s" % job["output_file"])
    # A refused ``--output`` write is otherwise invisible for a detached run:
    # the worker's stderr went nowhere, and the target looks merely unchanged.
    if job.get("output_written") is False:
        why = "writing it failed" if job.get("write_failed") else "nothing usable to write"
        lines.append("  note:     %s was not updated (%s)" % (job.get("output_target"), why))
        if job.get("rejected_file"):
            lines.append("  rejected: %s" % job["rejected_file"])
    if job.get("waited_out"):
        lines.append("  note:     still running when the wait timed out")
    if job.get("not_stopped"):
        lines.append("  note:     not cancelled; %s" % job["not_stopped"])
    if act is not None:
        lines += _render_activity(job, act, running, several)
    return "\n".join(lines)


def _render_activity(job: Dict[str, Any], act: Dict[str, Any], running: bool, several: bool) -> List[str]:
    count = int(act.get("count") or 0)
    summary = "  activity: %d tool use%s" % (count, "" if count == 1 else "s")
    tokens = act.get("context_tokens")
    if isinstance(tokens, int):
        summary += ", context {:,} tokens".format(tokens)
    lines = [summary]
    for entry in act.get("lines") or ():
        seconds = entry.get("s")
        stamp = "+%02d:%02d" % divmod(int(seconds), 60) if isinstance(seconds, (int, float)) else "+--:--"
        lines.append("    %s  %s" % (stamp, entry.get("line")))
    omitted = int(act.get("omitted") or 0)
    if omitted:
        lines.append("    (%d earlier line%s not shown)" % (omitted, "" if omitted == 1 else "s"))
    if act.get("dropped"):
        lines.append("    (some lines were dropped)")
    if running and act.get("may_be_stuck"):
        lines.append("  note:     %s" % activity.quiet_note(act.get("quiet_seconds") or 0))
    if running and several:
        lines.append("  next:     --since %s=%d" % (job.get("id"), count))
    elif running:
        lines.append("  next:     jobs wait %s --since %d" % (job.get("id"), count))
    return lines
