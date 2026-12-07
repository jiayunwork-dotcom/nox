# Copyright 2025 The Nox contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shared command time budgets for ``@nox.session(command_budget=...)``.

When a session is decorated with ``command_budget=<positive int>`` (milliseconds),
every subprocess started by :meth:`~nox.sessions.Session.run`,
:meth:`~nox.sessions.Session.run_always`,
:meth:`~nox.sessions.Session.run_install` and
:meth:`~nox.sessions.Session.install` during one execution shares a single
monotonic-clock budget.

Each command is timed independently from the successful creation of its direct
child process until Nox obtains its exit status. The exact elapsed nanoseconds
are summed (never rounded to whole milliseconds); the durations of overlapping
commands are counted separately so parallel commands remain allowed.

Once the sum reaches the limit, every command still running (including a child
whose launch raced the exhaustion and only started afterwards) is asked to
stop and its owning call waits for it to exit. Further actual launches are
refused with :class:`nox.command.CommandBudgetExceeded`. Commands that had
already obtained their exit status before exhaustion keep their normal return
and output handling.

A fresh :class:`CommandBudget` is created for every execution of a session, so
running the session again gets its own quota.
"""

from __future__ import annotations

import contextlib
import threading
from typing import TYPE_CHECKING, Any

from nox.popen import DEFAULT_TERMINATE_TIMEOUT

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterator

__all__ = ["CommandBudget", "validate_command_budget"]


def __dir__() -> list[str]:
    return __all__


def validate_command_budget(value: Any) -> int | None:
    """Validate and normalize the ``command_budget`` decorator argument.

    ``None`` disables the feature and keeps the historical behavior. Otherwise
    the value must be a positive integer number of milliseconds. Booleans are
    rejected explicitly (even though ``bool`` is a subclass of ``int``), as
    are floats, strings, zero and negative numbers.

    Raises:
        ValueError: if the value does not satisfy the contract.
    """
    if value is None:
        return None

    # bool must be checked before int because ``isinstance(True, int)`` is True.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = (
            "command_budget must be a positive integer number of milliseconds "
            f"or None to disable the feature; got {value!r}"
        )
        raise ValueError(msg)

    normalized: int = value
    return normalized


class _ActiveCommand:
    """A direct child process currently accounted to a :class:`CommandBudget`."""

    __slots__ = (
        "_kill_timer",
        "_stop_lock",
        "_stop_requested",
        "proc",
        "start_ns",
        "terminate_timeout",
    )

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        start_ns: int,
        terminate_timeout: float | None,
    ) -> None:
        self.proc = proc
        # Monotonic timestamp taken immediately after Popen returned
        # successfully; the duration is measured against the exit-status point.
        self.start_ns = start_ns
        self.terminate_timeout = terminate_timeout
        self._stop_requested = False
        self._stop_lock = threading.Lock()
        self._kill_timer: threading.Timer | None = None

    @property
    def stop_requested(self) -> bool:
        """Whether budget enforcement asked this child to stop."""
        return self._stop_requested

    def stop(self) -> None:
        """Stop the direct child (SIGTERM on POSIX), escalating to SIGKILL.

        Only the direct child handle is signalled, matching the feature's scope
        ("the above direct child processes"). The escalation watchdog makes
        sure a child that ignores the termination request cannot hold up the
        session forever; the owning call is still responsible for waiting for
        the process to exit.
        """
        with self._stop_lock:
            if self._stop_requested:
                return
            self._stop_requested = True

        terminate = getattr(self.proc, "terminate", None)
        if callable(terminate):
            with contextlib.suppress(Exception):
                terminate()

        grace = self.terminate_timeout
        if not isinstance(grace, (int, float)) or grace <= 0:
            grace = DEFAULT_TERMINATE_TIMEOUT

        timer = threading.Timer(grace, self._escalate_kill)
        timer.daemon = True
        self._kill_timer = timer
        timer.start()

    def _escalate_kill(self) -> None:
        kill = getattr(self.proc, "kill", None)
        if callable(kill):
            with contextlib.suppress(Exception):
                kill()

    def cancel_escalation(self) -> None:
        """Cancel the SIGKILL watchdog once the command has been reaped."""
        timer = self._kill_timer
        if timer is not None:
            timer.cancel()


class CommandBudget:
    """Thread-safe shared budget for one execution of a session.

    The object is shared by all calls made on behalf of one session execution,
    including calls issued from user-spawned threads. All state transitions
    are guarded by a single lock; the condition additionally tracks the number
    of in-flight session calls so :meth:`finish_callback` can drain them.
    """

    def __init__(self, limit_ms: int) -> None:
        self.limit_ms = limit_ms
        # Exact integer-nanosecond threshold; the caller accumulates exact
        # monotonic nanosecond durations without rounding to milliseconds.
        self.limit_ns = limit_ms * 1_000_000
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._used_ns = 0
        self._exhausted = False
        self._closed = False
        self._inflight = 0
        self._active: set[_ActiveCommand] = set()

    @property
    def exhausted(self) -> bool:
        """Whether the accumulated command time has reached the limit."""
        with self._lock:
            return self._exhausted

    @property
    def closed(self) -> bool:
        """Whether the session callback has finished and new calls are rejected."""
        with self._lock:
            return self._closed

    @property
    def used_ns(self) -> int:
        """The exact accumulated command time in monotonic nanoseconds."""
        with self._lock:
            return self._used_ns

    # ------------------------------------------------------------------
    # Session-method call lifecycle (the four public Session entry points)
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def call_scope(self) -> Iterator[None]:
        """Track one budgeted Session call for the duration of its body."""
        self.begin_call()
        try:
            yield
        finally:
            self.end_call()

    def begin_call(self) -> None:
        with self._condition:
            if self._closed:
                msg = (
                    "A command can only be started while the session callback "
                    "is executing; the session callback for this command_budget "
                    "session has already finished."
                )
                raise RuntimeError(msg)
            self._inflight += 1

    def end_call(self) -> None:
        with self._condition:
            self._inflight = max(0, self._inflight - 1)
            if self._inflight == 0:
                self._condition.notify_all()

    def finish_callback(self) -> None:
        """Close the gate to post-callback calls and drain initiated calls.

        The callback has returned (normally or via an exception). New calls
        now fail with ``RuntimeError``; this blocks until every call that had
        entered before the gate closed has fully completed, so the session
        result is only judged after all initiated commands are done.
        """
        with self._condition:
            self._closed = True
            while self._inflight > 0:
                self._condition.wait()

    # ------------------------------------------------------------------
    # Subprocess launch/accounting lifecycle (used by nox.popen)
    # ------------------------------------------------------------------

    def gate_launch(self) -> None:
        """Refuse a new actual subprocess start once the budget is exhausted."""
        with self._lock:
            if self._exhausted:
                from nox.command import CommandBudgetExceeded

                msg = (
                    f"The session's command budget of {self.limit_ms} ms has "
                    "been exhausted; refusing to start another command."
                )
                raise CommandBudgetExceeded(msg)

    def register(
        self,
        proc: subprocess.Popen[bytes],
        start_ns: int,
        *,
        terminate_timeout: float | None = None,
    ) -> _ActiveCommand:
        """Register a just-started direct child.

        If exhaustion was declared while the launch was in flight (between the
        pre-launch gate and the successful ``Popen`` return), the new child is
        stopped immediately; its owning call will raise
        :class:`~nox.command.CommandBudgetExceeded` once it exits.
        """
        record = _ActiveCommand(proc, start_ns, terminate_timeout)
        with self._lock:
            self._active.add(record)
            if self._exhausted:
                record.stop()
        return record

    def complete(self, record: _ActiveCommand, elapsed_ns: int) -> bool:
        """Account a finished command and enforce exhaustion.

        Adds the command's exact elapsed time to the shared total. If the total
        reaches the limit for the first time, every other command still running
        is stopped. Returns ``True`` when this particular command was stopped by
        the budget (so its call must raise
        :class:`~nox.command.CommandBudgetExceeded`); the command that crossed
        the threshold itself has already obtained its exit status and is not
        marked as stopped, preserving its normal return/output handling.
        """
        with self._lock:
            self._active.discard(record)
            if elapsed_ns > 0:
                self._used_ns += elapsed_ns

            victims: list[_ActiveCommand] = []
            if not self._exhausted and self._used_ns >= self.limit_ns:
                self._exhausted = True
                victims = [
                    active for active in self._active if not active.stop_requested
                ]
                for victim in victims:
                    victim.stop()

            return record.stop_requested

    def raise_if_stopped(self, record: _ActiveCommand) -> None:
        """Raise :class:`~nox.command.CommandBudgetExceeded` for a stopped call.

        Called by the subprocess launch layer after a budgeted command has
        been reaped and accounted. Commands that exited normally (including
        the command whose own accounting crossed the limit) are not marked
        stopped and return through the usual path.
        """
        if not record.stop_requested:
            return

        from nox.command import CommandBudgetExceeded

        msg = (
            "The command was stopped because the session's shared command budget"
            f" of {self.limit_ms} ms was exhausted."
        )
        raise CommandBudgetExceeded(msg)


def prepare_command_budget(global_config: Any, func: Any) -> CommandBudget | None:
    """Validate the platform/backend support and build the execution budget.

    Returns ``None`` when the session did not opt into ``command_budget``.

    The effective backend is resolved with the same precedence and fallback
    rules as :func:`nox.virtualenv.get_virtualenv`.

    Raises:
        ValueError: if the option is enabled but the value is invalid or the
            platform is not Linux / the effective backend is not
            ``virtualenv``. The caller (``SessionRunner.execute``) turns this
            into a failed result before the virtual environment is created.
    """
    value = getattr(func, "command_budget", None)
    if value is None:
        return None

    # Only a genuine positive int opts the session into the feature. Booleans
    # are rejected by validation below. Lightweight test doubles (for example
    # a bare ``mock.Mock``) expose an auto-generated attribute here; treat such
    # non-int values as "option absent", mirroring the install_only_env gate.
    if isinstance(value, bool) or not isinstance(value, int):
        return None

    # Re-validate so direct Func construction paths (e.g. value=0) are covered
    # too; the public decorator already normalized the value.
    value = validate_command_budget(value)
    assert value is not None

    import sys

    if not sys.platform.startswith("linux"):
        msg = (
            "command_budget is only supported on Linux with the 'virtualenv' "
            f"backend, but the current platform is {sys.platform!r}."
        )
        raise ValueError(msg)

    # Imported lazily to keep this module free of nox-internal import cycles.
    from nox.virtualenv import resolve_backend

    backends = (
        getattr(global_config, "force_venv_backend", None)
        or getattr(func, "venv_backend", None)
        or getattr(global_config, "default_venv_backend", None)
        or "virtualenv"
    ).split("|")

    backend = resolve_backend(*backends)
    if backend == "none" or getattr(func, "python", None) is False:
        backend = "none"

    if backend != "virtualenv":
        msg = (
            "command_budget is only supported with the 'virtualenv' backend "
            f"on Linux, but the resolved virtualenv backend is {backend!r}."
        )
        raise ValueError(msg)

    return CommandBudget(value)
