"""@package sct_milp.procs
@brief Registry of the child processes (jjs, CLI scripts, MILP workers) and the "terminating" flag of the pipeline.

@details The final pipeline (``LINUX_KIT/final_pipeline.py``) calls ``manage()`` and, on SIGTERM / SIGINT,
``terminate()``: no new child is started and every registered child is killed with its whole process group. A step
whose child was stopped raises ``Interrupted``. It derives from ``BaseException`` on purpose: the ``except Exception``
handlers that turn a failed step into a record (candidate ``error``, ``prep.json`` with a variant excluded, run
``ERROR``) must not see an interruption, so nothing is written and the step is redone at the next start.
Without ``manage()`` (run_milp.py, run_generator*.py, tests) the children are started as before (same process
group, so Ctrl+C in a terminal still reaches them) and nothing is ever terminated.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading

_lock = threading.RLock()
_children: dict[subprocess.Popen, bool] = {}          # process -> has its own process group
_terminating = threading.Event()
_managed = False
external_stop: int | None = None          # exit status of the child whose stop from outside terminated the pipeline
# exit statuses of a child stopped from outside: Popen returncode -SIGINT / -SIGTERM (POSIX) and the shell / JVM
# convention 128 + signal (the JVM handles SIGTERM and exits 143)
STOPPED_CODES = (-2, -15, 130, 143)


class Interrupted(BaseException):
    """The step was stopped (SIGTERM / SIGINT of the pipeline): not a result, nothing is to be recorded."""


def manage(on: bool = True) -> None:
    """The caller owns the children: each one gets its own process group, so ``terminate`` can kill its whole tree."""
    global _managed
    _managed = on


def managed() -> bool:
    return _managed


def terminating() -> bool:
    return _terminating.is_set()


def check() -> None:
    if _terminating.is_set():
        raise Interrupted("the pipeline is terminating")


def popen(cmd, own_group: bool | None = None, **kwargs) -> subprocess.Popen:
    """``subprocess.Popen`` of a registered child (call ``done`` when it has ended); raises ``Interrupted`` when the
    pipeline is terminating, so that no child can start after ``terminate``."""
    own = _managed if own_group is None else own_group
    if own and sys.platform != "win32":
        kwargs["start_new_session"] = True
    with _lock:
        check()
        p = subprocess.Popen(cmd, **kwargs)
        _children[p] = own
    return p


def kill_tree(p: subprocess.Popen, own_group: bool) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        elif own_group:
            os.killpg(p.pid, signal.SIGKILL)
        else:
            p.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


def done(p: subprocess.Popen) -> None:
    with _lock:
        _children.pop(p, None)


def check_child(returncode: int | None) -> None:
    """After a child ended: ``Interrupted`` if the pipeline is terminating or (managed) the child was stopped from
    outside with SIGINT / SIGTERM (e.g. a shutdown of the machine signals every process, or a manual kill of one JVM).
    The latter terminates the whole pipeline, as a SIGTERM to its main process does: otherwise one thread would be
    lost silently and the stop would come only after all the other work."""
    check()
    if _managed and returncode in STOPPED_CODES:
        global external_stop
        external_stop = returncode
        terminate()
        raise Interrupted(f"child stopped from outside (exit status {returncode})")


def terminate() -> int:
    """Set the flag and kill every registered child with its tree; returns how many were killed. Called from the
    signal handler: it only sets the flag and sends signals."""
    with _lock:
        _terminating.set()
        victims = list(_children.items())
    for p, own in victims:
        if p.poll() is None:
            kill_tree(p, own)
    return len(victims)


def reset() -> None:
    """Tests only: clear the flag and the registry."""
    global _managed, external_stop
    external_stop = None
    with _lock:
        _terminating.clear()
        _children.clear()
    _managed = False
