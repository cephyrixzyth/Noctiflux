"""Run a child process for a job so that cancelling the job also stops the child.

``run`` takes the arguments of ``subprocess.run``. A job runner marks its thread with
``watched`` (or ``watching``); only then is the child polled for cancellation. Everywhere
else ``run`` is exactly ``subprocess.run``.
"""
from contextlib import contextmanager
from functools import wraps
import inspect
import os
import signal
import subprocess
import threading
import time

_state = threading.local()
POLL_SECONDS = 0.25


@contextmanager
def watching(cancelled):
    previous = getattr(_state, "cancelled", None)
    _state.cancelled = cancelled or previous
    try:
        yield
    finally:
        _state.cancelled = previous


def watched(function):
    """Watch the ``cancelled`` argument of a job runner for the length of its call."""
    signature = inspect.signature(function)

    @wraps(function)
    def call(*args, **kwargs):
        with watching(signature.bind_partial(*args, **kwargs).arguments.get("cancelled")):
            return function(*args, **kwargs)
    return call


def is_cancelled():
    """Whether the job this thread works for has been cancelled."""
    cancelled = getattr(_state, "cancelled", None)
    return bool(cancelled and cancelled())


def check_cancelled():
    if is_cancelled():
        raise InterruptedError("Processing cancelled")


def stop(process):
    """Kill the child and, where it leads its own group, everything it started."""
    if os.name == "posix" and getattr(process, "own_group", False):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if process.poll() is None:
        process.kill()


def run(*popenargs, input=None, capture_output=False, timeout=None, check=False, **kwargs):
    cancelled = getattr(_state, "cancelled", None)
    if cancelled is None:
        return subprocess.run(*popenargs, input=input, capture_output=capture_output, timeout=timeout,
                              check=check, **kwargs)
    if cancelled():
        raise InterruptedError("Processing cancelled")
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    own_group = os.name == "posix" and "start_new_session" not in kwargs and "preexec_fn" not in kwargs
    if own_group:
        kwargs["start_new_session"] = True
    deadline = None if timeout is None else time.monotonic() + timeout
    with subprocess.Popen(*popenargs, **kwargs) as process:
        process.own_group = own_group
        try:
            while True:
                wait = POLL_SECONDS if deadline is None else min(POLL_SECONDS, deadline - time.monotonic())
                if wait <= 0:
                    raise subprocess.TimeoutExpired(process.args, timeout)
                try:
                    output, errors = process.communicate(input, timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    if cancelled():
                        raise InterruptedError("Processing cancelled") from None
        except BaseException:
            stop(process)
            raise
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, process.args, output=output, stderr=errors)
    return subprocess.CompletedProcess(process.args, process.returncode, output, errors)
