# Copyright 2017 Alethea Katherine Flowers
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

from __future__ import annotations

import contextlib
import locale
import subprocess
import sys
import time
from typing import IO, TYPE_CHECKING

from nox._install_env import get_active_guard

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nox._budget import CommandBudget
    from nox._install_env import InstallEnvPermit

__all__ = [
    "DEFAULT_INTERRUPT_TIMEOUT",
    "DEFAULT_TERMINATE_TIMEOUT",
    "decode_output",
    "popen",
]


def __dir__() -> list[str]:
    return __all__


DEFAULT_INTERRUPT_TIMEOUT = 0.3
DEFAULT_TERMINATE_TIMEOUT = 0.2


def shutdown_process(
    proc: subprocess.Popen[bytes],
    interrupt_timeout: float | None,
    terminate_timeout: float | None,
) -> tuple[bytes, bytes]:
    """Gracefully shutdown a child process."""
    with contextlib.suppress(subprocess.TimeoutExpired):
        return proc.communicate(timeout=interrupt_timeout)

    proc.terminate()

    with contextlib.suppress(subprocess.TimeoutExpired):
        return proc.communicate(timeout=terminate_timeout)

    proc.kill()

    return proc.communicate()


def decode_output(output: bytes) -> str:
    """Try to decode the given bytes with encodings from the system.

    :param output: output to decode
    :raises UnicodeDecodeError: if all encodings fail
    :return: decoded string
    """
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError:
        second_encoding = locale.getpreferredencoding()
        if second_encoding.casefold() in {"utf8", "utf-8"}:
            raise

        return output.decode(second_encoding)


def popen(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    silent: bool = False,
    stdout: int | IO[str] | None = None,
    stderr: int | IO[str] | None = subprocess.STDOUT,
    interrupt_timeout: float | None = DEFAULT_INTERRUPT_TIMEOUT,
    terminate_timeout: float | None = DEFAULT_TERMINATE_TIMEOUT,
    install_permit: InstallEnvPermit | None = None,
    budget: CommandBudget | None = None,
) -> tuple[int, str]:
    if silent and stdout is not None:
        msg = (
            "Can not specify silent and stdout; passing a custom stdout always silences"
            " the commands output in Nox's log."
        )
        raise ValueError(msg)

    if silent:
        stdout = subprocess.PIPE

    # Refuse a new actual launch once the shared command budget is exhausted.
    # This check is immediately before Popen; the budget register step below
    # closes the race where exhaustion happens while Popen is in flight.
    if budget is not None:
        budget.gate_launch()

    if install_permit is not None:
        # Claim the one-time permit and compute the environment carrying the
        # captured install-only values. This raises ValueError for forged,
        # ended, concurrent or already-used permits before any process is
        # started.
        env = install_permit.authorize(env)
        try:
            proc = subprocess.Popen(args, env=env, stdout=stdout, stderr=stderr)
        except BaseException:
            # The process was never created (or Popen failed before returning);
            # the permit stays reusable.
            install_permit.launch_failed()
            raise
        # The child process now exists; the permit is consumed regardless of
        # the exit code or later communication errors.
        install_permit.launch_started()
    else:
        # Strip install-only environment variables for every other launch,
        # including virtualenv creation/check commands that pass env=None and
        # would otherwise inherit the outer environment directly.
        guard = get_active_guard()
        if guard is not None:
            env = guard.strip_env(env)
        proc = subprocess.Popen(args, env=env, stdout=stdout, stderr=stderr)

    # Timing starts when the direct child has been successfully created.
    start_ns = time.monotonic_ns()
    budget_record = (
        budget.register(proc, start_ns, terminate_timeout=terminate_timeout)
        if budget is not None
        else None
    )

    try:
        try:
            out, _err = proc.communicate()
            sys.stdout.flush()

        except KeyboardInterrupt:
            out, _err = shutdown_process(proc, interrupt_timeout, terminate_timeout)
            if proc.returncode != 0:
                raise

        # ``wait`` obtains the final exit status; timing ends there.
        return_code = proc.wait()
    finally:
        end_ns = time.monotonic_ns()
        if budget_record is not None and budget is not None:
            try:
                # Adds the exact elapsed duration to the shared total and, if
                # the budget was reached, stops all still-running commands.
                budget.complete(budget_record, end_ns - budget_record.start_ns)
            finally:
                budget_record.cancel_escalation()

    if budget is not None and budget_record is not None:
        # Raises CommandBudgetExceeded when this child was stopped by budget
        # enforcement; normal completions return their code and output below.
        budget.raise_if_stopped(budget_record)

    return return_code, decode_output(out) if out else ""
