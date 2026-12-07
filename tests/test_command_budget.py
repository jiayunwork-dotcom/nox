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

"""Tests for the ``command_budget`` session option and shared budget."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

import pytest

import nox
import nox._budget
import nox.command
import nox.popen
import nox.sessions
from nox import _options, registry
from nox._budget import CommandBudget, _ActiveCommand, validate_command_budget
from nox._parametrize import Param

if TYPE_CHECKING:
    from collections.abc import Callable

RESOURCES = Path(__file__).parent.joinpath("resources")
PYTHON = sys.executable


def make_python_bin_dir(tmp_path: Path) -> str:
    """Create a bin directory containing a ``python`` symlink to this interpreter."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    python_link = bin_dir / "python"
    if python_link.exists() or python_link.is_symlink():
        python_link.unlink()
    python_link.symlink_to(PYTHON)
    return str(bin_dir)


class FakeEnv(mock.MagicMock):
    """A MagicMock that uses the real ProcessEnv._get_env implementation."""

    _get_env = nox.virtualenv.VirtualEnv._get_env


def make_fake_env(
    venv_backend: str = "virtualenv", bin_paths: list[str] | None = None
) -> FakeEnv:
    return FakeEnv(
        spec=nox.virtualenv.VirtualEnv,
        env={},
        venv_backend=venv_backend,
        bin_paths=bin_paths or ["/no/bin/for/you"],
    )


def make_runner(func: Any, tmp_path: Path | None = None) -> nox.sessions.SessionRunner:
    runner = nox.sessions.SessionRunner(
        name="budget-test",
        signatures=["budget-test"],
        func=func,
        global_config=_options.options.namespace(
            noxfile=str(RESOURCES / "noxfile.py"),
            envdir=str(tmp_path / "envdir") if tmp_path else "envdir",
            posargs=[],
            reuse_venv="no",
            default_venv_backend="virtualenv",
            force_venv_backend=None,
            error_on_missing_interpreters=False,
        ),
        manifest=mock.create_autospec(nox.manifest.Manifest),
    )
    runner._create_venv = mock.Mock()  # type: ignore[method-assign]
    runner.venv = make_fake_env()
    return runner


def make_session_with_budget(
    budget_ms: int = 10_000,
    *,
    tmp_path: Path | None = None,
) -> tuple[nox.sessions.Session, nox.sessions.SessionRunner, CommandBudget]:
    runner = nox.sessions.SessionRunner(
        name="budget-unit",
        signatures=["budget-unit"],
        func=mock.Mock(spec=["python"], python=None),
        global_config=_options.options.namespace(posargs=[]),
        manifest=mock.create_autospec(nox.manifest.Manifest),
    )
    bin_paths = [make_python_bin_dir(tmp_path)] if tmp_path else ["/no/bin/for/you"]
    runner.venv = make_fake_env(bin_paths=bin_paths)
    budget = CommandBudget(budget_ms)
    runner.command_budget = budget
    return nox.sessions.Session(runner=runner), runner, budget


@pytest.fixture(autouse=True)
def clean_registry() -> Any:
    registry._REGISTRY.clear()
    yield
    registry._REGISTRY.clear()


def sleep_cmd(seconds: float) -> list[str]:
    return [PYTHON, "-c", f"import time; time.sleep({seconds!r})"]


# ---------------------------------------------------------------------------
# Decoration-time validation
# ---------------------------------------------------------------------------


class TestDecoratorValidation:
    @pytest.mark.parametrize(
        "bad",
        [
            True,
            False,
            0,
            -1,
            -100,
            1.0,
            1.5,
            100.0,
            "100",
            "100ms",
            (100,),
            [100],
            {100},
            object(),
        ],
    )
    def test_invalid_values_rejected_at_factory_call(self, bad: Any) -> None:
        with pytest.raises(ValueError, match="command_budget"):
            nox.session(command_budget=bad)

    def test_invalid_value_rejected_when_decorating(self) -> None:
        with pytest.raises(ValueError, match="command_budget"):

            @nox.session(command_budget=0)
            def session_func(_session: nox.Session) -> None:
                pass

    @pytest.mark.parametrize("good", [1, 2, 100, 1000, 2_147_483_647])
    def test_valid_positive_int_accepted(self, good: int) -> None:
        assert validate_command_budget(good) == good

    def test_none_disables(self) -> None:
        assert validate_command_budget(None) is None

        @nox.session(command_budget=None)
        def session_func(_session: nox.Session) -> None:
            pass

        assert session_func.command_budget is None

    def test_valid_value_stored(self) -> None:
        @nox.session(command_budget=250)
        def session_func(_session: nox.Session) -> None:
            pass

        assert session_func.command_budget == 250

    def test_bare_decorator_without_option_unchanged(self) -> None:
        @nox.session
        def session_func(_session: nox.Session) -> None:
            pass

        assert session_func.command_budget is None

    def test_option_survives_func_copy(self) -> None:
        func = nox._decorators.Func(lambda _session: None, command_budget=1234)
        copied = func.copy()
        assert copied.command_budget == 1234

    def test_option_survives_parametrize_call(self) -> None:
        func = nox._decorators.Func(lambda _session, _x: None, command_budget=4321)
        calls = nox._decorators.Call.generate_calls(func, [Param(1, arg_names=("x",))])
        assert len(calls) == 1
        assert calls[0].command_budget == 4321

    def test_exception_is_command_failed_subclass(self) -> None:
        assert issubclass(nox.command.CommandBudgetExceeded, nox.command.CommandFailed)
        assert nox.CommandBudgetExceeded is nox.command.CommandBudgetExceeded


# ---------------------------------------------------------------------------
# Platform / backend gate
# ---------------------------------------------------------------------------


class TestBackendGate:
    def test_happy_gate_builds_budget(self) -> None:
        func = nox._decorators.Func(lambda _session: None, command_budget=1000)
        runner = make_runner(func)

        budget = nox._budget.prepare_command_budget(runner.global_config, runner.func)
        assert isinstance(budget, CommandBudget)
        assert budget.limit_ms == 1000
        assert budget.limit_ns == 1_000_000_000

    def test_none_value_means_no_budget(self) -> None:
        func = nox._decorators.Func(lambda _session: None)
        runner = make_runner(func)
        assert (
            nox._budget.prepare_command_budget(runner.global_config, runner.func)
            is None
        )

    def test_non_int_attribute_on_test_double_means_disabled(self) -> None:
        runner = make_runner(mock.Mock())
        # A bare Mock exposes an auto-generated command_budget attribute; the
        # gate only opts in for a genuine positive int.
        assert (
            nox._budget.prepare_command_budget(runner.global_config, runner.func)
            is None
        )

    @pytest.mark.parametrize(
        ("platform", "backend", "python_value", "expected_fragment"),
        [
            ("darwin", None, None, "Linux"),
            ("win32", None, None, "Linux"),
            ("linux", "venv", None, "virtualenv"),
            ("linux", "uv", None, "virtualenv"),
            ("linux", "conda", None, "virtualenv"),
            ("linux", "mamba", None, "virtualenv"),
            ("linux", None, False, "virtualenv"),
        ],
    )
    def test_unsupported_config_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        platform: str,
        backend: str | None,
        python_value: Any,
        expected_fragment: str,
    ) -> None:
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setattr(
            nox.virtualenv,
            "OPTIONAL_VENVS",
            {
                **nox.virtualenv.OPTIONAL_VENVS,
                "uv": True,
                "conda": True,
                "mamba": True,
                "micromamba": True,
            },
        )
        func = nox._decorators.Func(
            lambda _session: None,
            venv_backend=backend,
            python=python_value,
            command_budget=1000,
        )
        runner = make_runner(func)

        with pytest.raises(ValueError, match=expected_fragment):
            nox._budget.prepare_command_budget(runner.global_config, runner.func)

    def test_execute_marks_failed_and_does_not_create_venv(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")

        @nox.session(command_budget=1000)
        def session_func(_session: nox.Session) -> None:
            raise AssertionError("session body must not run")  # noqa: EM101, TRY003

        runner = make_runner(session_func)
        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        cast(Any, runner._create_venv).assert_not_called()
        assert runner.command_budget is None

    def test_force_none_backend_rejected_before_venv(self) -> None:
        @nox.session(command_budget=1000)
        def session_func(_session: nox.Session) -> None:
            raise AssertionError("session body must not run")  # noqa: EM101, TRY003

        runner = make_runner(session_func)
        runner.global_config.force_venv_backend = "none"
        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        cast(Any, runner._create_venv).assert_not_called()


# ---------------------------------------------------------------------------
# Budget accounting primitives
# ---------------------------------------------------------------------------


class _FakeProc:
    """Minimal Popen stand-in recording stop signals."""

    def __init__(self) -> None:
        self.returncode = 0
        self.terminated = 0
        self.killed = 0

    def terminate(self) -> None:
        self.terminated += 1

    def kill(self) -> None:
        self.killed += 1

    def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""

    def wait(self) -> int:
        return 0


class TestBudgetAccounting:
    def test_durations_sum_exact_nanoseconds_without_ms_truncation(self) -> None:
        budget = CommandBudget(60_000)  # 60 s, far above the tiny durations
        record = budget.register(cast(Any, _FakeProc()), time.monotonic_ns())

        assert budget.complete(record, 1_234_567) is False
        record2 = budget.register(cast(Any, _FakeProc()), time.monotonic_ns())
        assert budget.complete(record2, 2_345_678) is False

        assert budget.used_ns == 3_580_245
        assert budget.exhausted is False

    def test_threshold_is_exact_integer_milliseconds(self) -> None:
        budget = CommandBudget(1)  # 1 ms == 1_000_000 ns
        record = budget.register(cast(Any, _FakeProc()), 0)
        assert budget.complete(record, 999_999) is False
        assert budget.exhausted is False

        crosser = budget.register(cast(Any, _FakeProc()), 0)
        assert budget.complete(crosser, 1) is False
        assert budget.exhausted is True

    def test_crossing_completion_does_not_stop_itself_but_stops_others(self) -> None:
        budget = CommandBudget(100)  # 100 ms
        victim_proc = _FakeProc()
        victim = budget.register(cast(Any, victim_proc), time.monotonic_ns())

        crosser = budget.register(cast(Any, _FakeProc()), time.monotonic_ns())
        stopped_crosser = budget.complete(crosser, 100 * 1_000_000)

        # The command whose accounting crossed the limit already has its exit
        # status and keeps normal handling.
        assert stopped_crosser is False
        assert crosser.stop_requested is False
        # The still-running sibling is stopped.
        assert victim.stop_requested is True
        assert victim_proc.terminated == 1
        budget.complete(victim, 10)

    def test_gate_refuses_after_exhaustion(self) -> None:
        budget = CommandBudget(1)
        record = budget.register(cast(Any, _FakeProc()), 0)
        budget.complete(record, 1_000_000)
        assert budget.exhausted

        with pytest.raises(nox.command.CommandBudgetExceeded, match="budget"):
            budget.gate_launch()

    def test_launch_racing_exhaustion_is_stopped_immediately(self) -> None:
        budget = CommandBudget(1)
        first = budget.register(cast(Any, _FakeProc()), 0)
        budget.complete(first, 1_000_000)
        assert budget.exhausted

        # A Popen that succeeded after exhaustion (the pre-launch gate passed
        # before the crossing) is registered and must be stopped.
        late_proc = _FakeProc()
        late = budget.register(cast(Any, late_proc), time.monotonic_ns())
        assert late.stop_requested is True
        assert late_proc.terminated == 1

        # Its completion reports that the call must raise BudgetExceeded.
        assert budget.complete(late, 500) is True
        late.cancel_escalation()

    def test_call_scope_tracks_inflight_and_finish_drains(self) -> None:
        budget = CommandBudget(10_000)
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                with budget.call_scope():
                    entered.set()
                    assert release.wait(10)
            except BaseException as exc:  # pragma: no cover - recorded
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        assert entered.wait(5)

        finisher = threading.Thread(target=budget.finish_callback)
        finisher.start()
        # finish_callback must block while the call is in flight.
        time.sleep(0.1)
        assert finisher.is_alive()

        release.set()
        thread.join(5)
        finisher.join(5)
        assert not thread.is_alive()
        assert not finisher.is_alive()
        assert errors == []
        assert budget.closed is True

        # Calls initiated after the callback ended are rejected.
        with pytest.raises(RuntimeError, match="callback"):
            budget.begin_call()

    def test_each_execution_gets_fresh_budget(self) -> None:
        first = CommandBudget(10)
        record = first.register(cast(Any, _FakeProc()), 0)
        first.complete(record, 10 * 1_000_000)
        assert first.exhausted

        second = CommandBudget(10)
        assert second.exhausted is False
        assert second.used_ns == 0

    def test_stop_is_idempotent_and_escalates_to_kill(self) -> None:
        proc = _FakeProc()
        record = _ActiveCommand(cast(Any, proc), 0, 0.05)
        record.stop()
        record.stop()  # a second stop must not signal twice
        assert proc.terminated == 1

        # The SIGKILL watchdog fires for a child that ignores SIGTERM.
        deadline = time.monotonic() + 5
        while proc.killed == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert proc.killed == 1
        record.cancel_escalation()

    def test_stop_tolerates_minimal_proc_and_invalid_grace(self) -> None:
        class BareProc:
            returncode = -15

        # terminate_timeout=None falls back to the default grace; a proc
        # without terminate/kill attributes must not break enforcement.
        record = _ActiveCommand(cast(Any, BareProc()), 0, None)
        record.stop()
        time.sleep(0.35)  # let the default-grace watchdog fire
        record.cancel_escalation()

    def test_zero_elapsed_is_not_added(self) -> None:
        budget = CommandBudget(10_000)
        record = budget.register(cast(Any, _FakeProc()), 0)
        assert budget.complete(record, 0) is False
        assert budget.used_ns == 0

    def test_raise_if_stopped(self) -> None:
        budget = CommandBudget(10)
        normal = budget.register(cast(Any, _FakeProc()), 0)
        budget.complete(normal, 1)
        budget.raise_if_stopped(normal)  # normal completion: no exception

        stopped_proc = _FakeProc()
        stopped = budget.register(cast(Any, stopped_proc), 0)
        stopped.stop()  # simulate enforcement having stopped this child
        with pytest.raises(nox.command.CommandBudgetExceeded, match="exhausted"):
            budget.raise_if_stopped(stopped)
        stopped.cancel_escalation()


# ---------------------------------------------------------------------------
# Session-level routing and shared accounting
# ---------------------------------------------------------------------------


class TestSessionRouting:
    def test_four_entry_points_share_one_budget(self, tmp_path: Path) -> None:
        session, _runner, budget = make_session_with_budget(60_000, tmp_path=tmp_path)

        observations: dict[str, str] = {}
        observations["run"] = cast(
            str, session.run(*[PYTHON, "-c", "print('a')"], silent=True)
        ).strip()
        observations["run_install"] = cast(
            str,
            session.run_install(*[PYTHON, "-c", "print('b')"], silent=True),
        ).strip()
        observations["run_always"] = cast(
            str,
            session.run_always(*[PYTHON, "-c", "print('c')"], silent=True),
        ).strip()
        # install routes through the same budgeted _run path; use the real
        # pip entry point but patch Popen so no package is actually installed.
        with mock.patch("nox.popen.subprocess.Popen") as popen_mock:
            popen_mock.return_value = _FakeProc()
            session.install("some-package")

        assert observations == {
            "run": "a",
            "run_install": "b",
            "run_always": "c",
        }
        assert popen_mock.call_count == 1
        # Every launched command contributed its measured duration.
        assert budget.used_ns > 0
        assert budget.exhausted is False

    def test_install_is_billed_through_execute_and_report_flag(
        self, tmp_path: Path
    ) -> None:
        @nox.session(command_budget=60_000)
        def session_func(session: nox.Session) -> None:
            session.install("some-package")

        runner = make_runner(session_func, tmp_path=tmp_path)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        with mock.patch("nox.popen.subprocess.Popen") as popen_mock:
            popen_mock.return_value = _FakeProc()
            result = runner.execute()

        assert result.status == nox.sessions.Status.SUCCESS, result.reason
        assert isinstance(runner.command_budget, CommandBudget)
        assert runner.command_budget.used_ns > 0
        assert popen_mock.call_count == 1
        assert result.serialize()["command_budget_exhausted"] is False

    def test_skipped_install_does_not_launch_or_bill(self, tmp_path: Path) -> None:
        @nox.session(command_budget=60_000)
        def session_func(session: nox.Session) -> None:
            session.install("some-package")
            session.run_install("python", "-c", "pass")

        runner = make_runner(session_func, tmp_path=tmp_path)
        runner.global_config.no_install = True
        cast(Any, runner.venv)._reused = True
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        with mock.patch("nox.popen.subprocess.Popen") as popen_mock:
            result = runner.execute()

        assert result.status == nox.sessions.Status.SUCCESS, result.reason
        # Both install and run_install took their --no-install/reused skip
        # branches, so no subprocess was started.
        popen_mock.assert_not_called()
        assert runner.command_budget is not None
        assert runner.command_budget.used_ns == 0

    def test_launch_failure_is_not_billed(self) -> None:
        session, _runner, budget = make_session_with_budget(10_000)

        with pytest.raises(nox.command.CommandFailed):
            session.run("definitely-not-a-real-nox-budget-command-xyz")

        assert budget.used_ns == 0
        assert budget.exhausted is False
        # The budget still works for a real command afterwards.
        out = session.run(*[PYTHON, "-c", "print('ok')"], silent=True)
        assert cast(str, out).strip() == "ok"
        assert budget.used_ns > 0

    def test_post_callback_calls_raise_runtime_error(self, tmp_path: Path) -> None:
        session, _runner, budget = make_session_with_budget(10_000, tmp_path=tmp_path)
        budget.finish_callback()
        assert budget.closed

        calls: tuple[Callable[[], Any], ...] = (
            lambda: session.run(PYTHON, "-c", "pass"),
            lambda: session.run_install(PYTHON, "-c", "pass"),
            lambda: session.run_always(PYTHON, "-c", "pass"),
            lambda: session.install("some-package"),
        )
        for call in calls:
            with pytest.raises(RuntimeError, match="callback"):
                call()


# ---------------------------------------------------------------------------
# Exhaustion behavior through SessionRunner.execute
# ---------------------------------------------------------------------------


class TestExhaustionExecution:
    def test_sequential_overrun_fails_and_marks_report(self, tmp_path: Path) -> None:
        @nox.session(command_budget=50)
        def session_func(session: nox.Session) -> None:
            # ~250 ms of command time crosses the 50 ms budget; this command
            # has already exited and keeps its normal (success) handling.
            session.run(*sleep_cmd(0.25))
            # The next actual launch is refused.
            session.run(*[PYTHON, "-c", "print('never')"])

        runner = make_runner(session_func, tmp_path=tmp_path)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        assert runner.command_budget is not None
        assert runner.command_budget.exhausted is True
        serialized = result.serialize()
        assert serialized["command_budget_exhausted"] is True
        assert "budget" in (result.reason or "").lower()

    def test_caught_budget_exception_still_fails_session(self, tmp_path: Path) -> None:
        @nox.session(command_budget=50)
        def session_func(session: nox.Session) -> None:
            session.run(*sleep_cmd(0.25))
            # The callback intentionally swallows the enforcement error.
            with contextlib.suppress(nox.command.CommandBudgetExceeded):
                session.run(*[PYTHON, "-c", "print('never')"])

        runner = make_runner(session_func, tmp_path=tmp_path)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        assert result.serialize()["command_budget_exhausted"] is True

    def test_parallel_commands_each_count_and_long_one_is_killed(
        self, tmp_path: Path
    ) -> None:
        @nox.session(command_budget=300)
        def session_func(session: nox.Session) -> None:
            errors: list[BaseException] = []
            started = threading.Event()

            def long_command() -> None:
                try:
                    started.set()
                    session.run(*sleep_cmd(30), silent=True)
                    errors.append(AssertionError("long command was not stopped"))
                except BaseException as exc:  # recorded for assertions
                    errors.append(exc)

            worker = threading.Thread(target=long_command)
            worker.start()
            assert started.wait(5)

            # ~800 ms of wall time crosses the 300 ms shared budget; the
            # overlapping long command is charged its own duration as well
            # and is stopped while still running.
            session.run(*sleep_cmd(0.8))

            worker.join(20)
            assert not worker.is_alive()
            assert len(errors) == 1
            assert isinstance(errors[0], nox.command.CommandBudgetExceeded)

        runner = make_runner(session_func, tmp_path=tmp_path)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        assert runner.command_budget is not None
        assert runner.command_budget.exhausted is True
        # Both overlapping intervals were added independently.
        assert runner.command_budget.used_ns >= 800_000_000

    def test_callback_waits_for_in_flight_threads(self, tmp_path: Path) -> None:
        @nox.session(command_budget=60_000)
        def session_func(session: nox.Session) -> None:
            def worker() -> None:
                session.run(*sleep_cmd(0.4), silent=True)

            thread = threading.Thread(target=worker)
            thread.start()
            # Return from the callback while the command is still running.
            # execute()'s finish_callback must drain the in-flight call.

        runner = make_runner(session_func, tmp_path=tmp_path)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        start = time.monotonic()
        result = runner.execute()
        elapsed = time.monotonic() - start

        assert result.status == nox.sessions.Status.SUCCESS, result.reason
        # The run could not have been judged before the ~0.4 s command and the
        # worker's call had finished; finish_callback waited for the scope.
        assert elapsed >= 0.35

    def test_second_execute_gets_independent_budget(self, tmp_path: Path) -> None:
        @nox.session(command_budget=50)
        def session_func(session: nox.Session) -> None:
            session.run(*sleep_cmd(0.2))

        runner = make_runner(session_func, tmp_path=tmp_path)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        first = runner.execute()
        assert first.status == nox.sessions.Status.FAILED
        first_budget = runner.command_budget
        assert first_budget is not None
        assert first_budget.exhausted

        second = runner.execute()
        assert second.status == nox.sessions.Status.FAILED  # slow command
        second_budget = runner.command_budget
        assert second_budget is not None
        assert second_budget is not first_budget
        assert second_budget.exhausted is True
        # The new budget measured only this execution's ~0.2 s command.
        assert second_budget.used_ns >= 200_000_000

    def test_none_budget_session_has_no_report_field(self, tmp_path: Path) -> None:
        @nox.session
        def session_func(session: nox.Session) -> None:
            session.run(*[PYTHON, "-c", "print('plain')"], silent=True)

        runner = make_runner(session_func, tmp_path=tmp_path)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        result = runner.execute()
        assert result.status == nox.sessions.Status.SUCCESS, result.reason
        assert runner.command_budget is None
        assert "command_budget_exhausted" not in result.serialize()


# ---------------------------------------------------------------------------
# Launch-layer integration with a real budget object
# ---------------------------------------------------------------------------


class TestPopenBudgetIntegration:
    def test_popen_times_and_accounts_real_command(self) -> None:
        budget = CommandBudget(60_000)
        return_code, output = nox.popen.popen(
            [PYTHON, "-c", "print('budget-popen')"],
            silent=True,
            budget=budget,
        )
        assert return_code == 0
        assert output.strip() == "budget-popen"
        assert budget.used_ns > 0
        assert budget.exhausted is False

    def test_popen_refuses_after_exhaustion(self) -> None:
        budget = CommandBudget(1)
        record = budget.register(cast(Any, _FakeProc()), 0)
        budget.complete(record, 1_000_000)

        with pytest.raises(nox.command.CommandBudgetExceeded):
            nox.popen.popen([PYTHON, "-c", "pass"], budget=budget)

    def test_command_run_forwards_budget(self) -> None:
        budget = CommandBudget(60_000)
        result = nox.command.run(
            [PYTHON, "-c", "print('forwarded')"],
            silent=True,
            budget=budget,
        )
        assert "forwarded" in result
        assert budget.used_ns > 0


# ---------------------------------------------------------------------------
# Full CLI / Noxfile integration
# ---------------------------------------------------------------------------


class TestNoxfileIntegration:
    def test_report_records_exhaustion_for_enabled_sessions(
        self, tmp_path: Path
    ) -> None:
        noxfile = tmp_path / "noxfile_budget_cli.py"
        report = tmp_path / "report.json"
        noxfile.write_text(
            """
from __future__ import annotations
import nox

@nox.session(command_budget=60000)
def budget_ok(session: nox.Session) -> None:
    out = session.run("python", "-c", "print('ok')", silent=True)
    assert "ok" in out

@nox.session(command_budget=50)
def budget_exhausted(session: nox.Session) -> None:
    session.run("python", "-c", "import time; time.sleep(0.25)")
    try:
        session.run("python", "-c", "print('never')")
    except nox.command.CommandBudgetExceeded:
        pass

@nox.session(requires=["budget_exhausted"])
def downstream(session: nox.Session) -> None:
    print("DOWNSTREAM_RAN")
    session.run("python", "-c", "print('downstream')")
""",
            encoding="utf-8",
        )

        env = dict(os.environ)
        env["NOX_DEFAULT_VENV_BACKEND"] = "virtualenv"

        job = subprocess.run(
            [
                PYTHON,
                "-m",
                "nox",
                "--noxfile",
                str(noxfile),
                "--envdir",
                str(tmp_path / ".nox"),
                "--session",
                "budget_ok",
                "budget_exhausted",
                "downstream",
                "--non-interactive",
                "--report",
                str(report),
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=300,
            check=False,
        )
        assert job.returncode == 1, job.stderr

        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["result"] == 0
        by_name = {entry["name"]: entry for entry in data["sessions"]}
        assert by_name["budget_ok"]["result"] == "success"
        assert by_name["budget_ok"]["command_budget_exhausted"] is False
        assert by_name["budget_exhausted"]["result"] == "failed"
        assert by_name["budget_exhausted"]["command_budget_exhausted"] is True
        # The requiring session is aborted because its prerequisite failed, and
        # its body (and any command) never ran.
        assert by_name["downstream"]["result"] == "aborted"
        assert "command_budget_exhausted" not in by_name["downstream"]
        assert "DOWNSTREAM_RAN" not in job.stdout
        assert "Prerequisite session budget_exhausted was not successful" in (
            job.stderr + job.stdout
        )

    def test_unsupported_backend_fails_before_subprocess(self, tmp_path: Path) -> None:
        noxfile = tmp_path / "noxfile_budget_gate.py"
        noxfile.write_text(
            """
from __future__ import annotations
import nox

@nox.session(command_budget=1000, venv_backend="venv")
def gated(session: nox.Session) -> None:
    raise AssertionError("session body must not run")
""",
            encoding="utf-8",
        )

        job = subprocess.run(
            [
                PYTHON,
                "-m",
                "nox",
                "--noxfile",
                str(noxfile),
                "--envdir",
                str(tmp_path / ".nox-gate"),
                "--session",
                "gated",
                "--non-interactive",
            ],
            env=dict(os.environ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        assert job.returncode == 1
        assert "command_budget" in job.stderr
        assert "virtualenv" in job.stderr
        # No virtual environment was created for the rejected session.
        assert not (tmp_path / ".nox-gate" / "gated").exists()

    def test_invalid_decorator_value_fails_noxfile_loading(
        self, tmp_path: Path
    ) -> None:
        noxfile = tmp_path / "noxfile_bad.py"
        noxfile.write_text(
            """
from __future__ import annotations
import nox

@nox.session(command_budget=True)
def bad(session: nox.Session) -> None:
    pass
""",
            encoding="utf-8",
        )

        job = subprocess.run(
            [
                PYTHON,
                "-m",
                "nox",
                "--noxfile",
                str(noxfile),
                "--envdir",
                str(tmp_path / ".nox-bad"),
                "--session",
                "bad",
                "--non-interactive",
            ],
            env=dict(os.environ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        # The ValueError is raised while the Noxfile is imported.
        assert job.returncode != 0
        assert "command_budget" in (job.stderr + job.stdout)
