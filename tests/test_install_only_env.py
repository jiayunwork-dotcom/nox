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

"""Tests for the ``install_only_env`` session option and one-time permits."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest

import nox
import nox._install_env
import nox.command
import nox.popen
import nox.sessions
from nox import _options, registry
from nox._install_env import InstallEnvPermit, InstallOnlyEnvGuard

RESOURCES = Path(__file__).parent.joinpath("resources")
PYTHON = sys.executable

SECRET = "IOE_TEST_SECRET"  # noqa: S105 - test environment variable *name*
OTHER = "IOE_TEST_OTHER"
MISSING = "IOE_TEST_MISSING"


def echo_env(name: str) -> list[str]:
    """Return a command that prints ``name``'s value or ``<absent>``."""
    return [
        PYTHON,
        "-c",
        f"import os; print(os.environ.get({name!r}, '<absent>'))",
    ]


def strip_output(output: Any) -> str:
    """Narrow a silent ``session.run*`` result to its captured string."""
    assert isinstance(output, str)
    return output.strip()


class FakeEnv(mock.MagicMock):
    """A MagicMock that uses the real ProcessEnv._get_env implementation."""

    _get_env = nox.virtualenv.VirtualEnv._get_env


def make_fake_env(venv_backend: str = "virtualenv") -> FakeEnv:
    return FakeEnv(
        spec=nox.virtualenv.VirtualEnv,
        env={},
        venv_backend=venv_backend,
        bin_paths=["/no/bin/for/you"],
    )


def make_python_bin_dir(tmp_path: Path) -> str:
    """Create a bin directory containing a ``python`` symlink to this interpreter."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    python_link = bin_dir / "python"
    if python_link.exists() or python_link.is_symlink():
        python_link.unlink()
    python_link.symlink_to(PYTHON)
    return str(bin_dir)


def make_runner(func: Any) -> nox.sessions.SessionRunner:
    runner = nox.sessions.SessionRunner(
        name="ioe-test",
        signatures=["ioe-test"],
        func=func,
        global_config=_options.options.namespace(
            noxfile=str(RESOURCES / "noxfile.py"),
            envdir="envdir",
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


def make_session_with_guard(
    names: tuple[str, ...] = (SECRET,),
    values: dict[str, str] | None = None,
) -> tuple[nox.sessions.Session, nox.sessions.SessionRunner, InstallOnlyEnvGuard]:
    runner = nox.sessions.SessionRunner(
        name="ioe-unit",
        signatures=["ioe-unit"],
        func=mock.Mock(spec=["python"], python=None),
        global_config=_options.options.namespace(posargs=[]),
        manifest=mock.create_autospec(nox.manifest.Manifest),
    )
    runner.venv = make_fake_env()
    guard = InstallOnlyEnvGuard(names)
    if values is not None:
        guard._values = dict(values)
    runner.install_only_guard = guard
    return nox.sessions.Session(runner=runner), runner, guard


@pytest.fixture(autouse=True)
def clean_registry() -> Any:
    registry._REGISTRY.clear()
    yield
    registry._REGISTRY.clear()


# ---------------------------------------------------------------------------
# Decoration-time validation
# ---------------------------------------------------------------------------


class TestDecoratorValidation:
    @pytest.mark.parametrize(
        "bad",
        [
            (),
            [],
            ["A"],
            "A",
            ("A", "A"),
            ("",),
            ("A", ""),
            ("A=B",),
            ("A\x00",),
            (1,),
            ("A", 2),
            ("A", None),
            ("A", 1.5),
        ],
    )
    def test_invalid_values_rejected_at_factory_call(self, bad: Any) -> None:
        with pytest.raises(ValueError, match="install_only_env"):
            nox.session(install_only_env=bad)

    def test_invalid_value_rejected_when_decorating(self) -> None:
        with pytest.raises(ValueError, match="install_only_env"):

            @nox.session(install_only_env=("A=B",))
            def session_func(_session: nox.Session) -> None:
                pass

    def test_none_disables(self) -> None:
        @nox.session(install_only_env=None)
        def session_func(_session: nox.Session) -> None:
            pass

        assert session_func.install_only_env is None

    def test_valid_tuple_stored_normalized(self) -> None:
        @nox.session(install_only_env=("PIP_INDEX_URL", "PIP_TOKEN"))
        def session_func(_session: nox.Session) -> None:
            pass

        assert session_func.install_only_env == ("PIP_INDEX_URL", "PIP_TOKEN")

    def test_tuple_subclass_accepted(self) -> None:
        class Names(tuple):  # type: ignore[type-arg]
            pass

        @nox.session(install_only_env=Names(("A", "B")))
        def session_func(_session: nox.Session) -> None:
            pass

        assert session_func.install_only_env == ("A", "B")

    def test_bare_decorator_without_option_unchanged(self) -> None:
        @nox.session
        def session_func(_session: nox.Session) -> None:
            pass

        assert session_func.install_only_env is None

    def test_option_survives_func_copy(self) -> None:
        func = nox._decorators.Func(lambda _session: None, install_only_env=("A", "B"))
        copied = func.copy()
        assert copied.install_only_env == ("A", "B")

    def test_option_survives_parametrize_call(self) -> None:
        from nox._parametrize import Param

        func = nox._decorators.Func(lambda _session, _x: None, install_only_env=("A",))
        calls = nox._decorators.Call.generate_calls(func, [Param(1, arg_names=("x",))])
        assert len(calls) == 1
        assert calls[0].install_only_env == ("A",)


# ---------------------------------------------------------------------------
# Platform / backend gate
# ---------------------------------------------------------------------------


class TestBackendGate:
    def test_happy_gate_builds_guard_and_captures(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(SECRET, "outer-secret")
        monkeypatch.delenv(MISSING, raising=False)

        func = nox._decorators.Func(
            lambda _session: None, install_only_env=(SECRET, MISSING)
        )
        runner = make_runner(func)

        guard = nox._install_env.prepare_install_only_guard(
            runner.global_config, runner.func
        )
        assert isinstance(guard, InstallOnlyEnvGuard)
        assert guard.names == (SECRET, MISSING)
        assert guard.captured_values() == {SECRET: "outer-secret"}

    @pytest.mark.parametrize(
        ("platform", "backend", "python_value", "expected_fragment"),
        [
            ("darwin", None, None, "Linux"),
            ("win32", None, None, "Linux"),
            ("linux", "venv", None, "virtualenv"),
            ("linux", "uv", None, "virtualenv"),
            ("linux", "conda", None, "virtualenv"),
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
        # Pretend optional backends are installed so resolution reaches them
        # instead of failing with "No backends present".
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
            install_only_env=(SECRET,),
        )
        runner = make_runner(func)

        with pytest.raises(ValueError, match=expected_fragment):
            nox._install_env.prepare_install_only_guard(
                runner.global_config, runner.func
            )

    def test_execute_marks_failed_and_does_not_create_venv(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")

        @nox.session(install_only_env=(SECRET,))
        def session_func(_session: nox.Session) -> None:
            raise AssertionError("session body must not run")  # noqa: EM101, TRY003

        runner = make_runner(session_func)
        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        cast(Any, runner._create_venv).assert_not_called()
        assert runner.install_only_guard is None
        assert nox._install_env.get_active_guard() is None

    def test_force_none_backend_rejected_before_venv(self) -> None:
        @nox.session(install_only_env=(SECRET,))
        def session_func(_session: nox.Session) -> None:
            raise AssertionError("session body must not run")  # noqa: EM101, TRY003

        runner = make_runner(session_func)
        runner.global_config.force_venv_backend = "none"
        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        cast(Any, runner._create_venv).assert_not_called()


# ---------------------------------------------------------------------------
# End-to-end isolation through Session / SessionRunner.execute
# ---------------------------------------------------------------------------


class TestEnvIsolation:
    def test_all_unpermitted_launches_strip_names(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(SECRET, "outer-secret")
        monkeypatch.setenv(OTHER, "keep-me")
        monkeypatch.delenv(MISSING, raising=False)

        observations: dict[str, str] = {}

        @nox.session(install_only_env=(SECRET, MISSING))
        def session_func(session: nox.Session) -> None:
            session.env[SECRET] = "session-env-secret"

            observations["run_default"] = strip_output(
                session.run(*echo_env(SECRET), silent=True)
            )
            observations["run_with_call_env"] = strip_output(
                session.run(
                    *echo_env(SECRET),
                    env={SECRET: "call-env-secret"},
                    silent=True,
                )
            )
            observations["run_other_var"] = strip_output(
                session.run(*echo_env(OTHER), silent=True)
            )
            observations["run_install_no_permit"] = strip_output(
                session.run_install(*echo_env(SECRET), silent=True)
            )
            observations["run_install_call_env_no_outer"] = strip_output(
                session.run_install(
                    *echo_env(SECRET),
                    env={SECRET: "call-env-secret"},
                    include_outer_env=False,
                    silent=True,
                )
            )
            observations["run_always_no_permit"] = strip_output(
                session.run_always(*echo_env(SECRET), silent=True)
            )

            # Permitted delivery of the snapshot.
            permit = session.install_env()
            observations["permitted"] = strip_output(
                session.run_install(
                    *echo_env(SECRET),
                    env={SECRET: "call-override", MISSING: "call-missing"},
                    include_outer_env=False,
                    silent=True,
                    install_env=permit,
                )
            )

            # A name absent at capture time is never delivered.
            permit2 = session.install_env()
            observations["missing_name"] = strip_output(
                session.run_install(
                    *echo_env(MISSING),
                    env={MISSING: "call-missing"},
                    include_outer_env=False,
                    silent=True,
                    install_env=permit2,
                )
            )

        runner = make_runner(session_func)
        result = runner.execute()
        assert result.status == nox.sessions.Status.SUCCESS, result.reason

        assert observations["run_default"] == "<absent>"
        assert observations["run_with_call_env"] == "<absent>"
        assert observations["run_other_var"] == "keep-me"
        assert observations["run_install_no_permit"] == "<absent>"
        assert observations["run_install_call_env_no_outer"] == "<absent>"
        assert observations["run_always_no_permit"] == "<absent>"
        assert observations["permitted"] == "outer-secret"
        assert observations["missing_name"] == "<absent>"

        # os.environ was not mutated by the feature.
        assert os.environ[SECRET] == "outer-secret"
        assert os.environ[OTHER] == "keep-me"
        assert MISSING not in os.environ
        # The global guard is torn down after execution.
        assert nox._install_env.get_active_guard() is None
        assert runner.install_only_guard is not None
        assert not runner.install_only_guard.is_active()

    def test_install_with_permit_delivers_snapshot_to_popen(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(SECRET, "pip-credential")

        @nox.session(install_only_env=(SECRET, MISSING))
        def session_func(session: nox.Session) -> None:
            permit = session.install_env()
            session.install(
                "some-private-package",
                env={SECRET: "call-env", MISSING: "also-call"},
                include_outer_env=False,
                install_env=permit,
            )

        runner = make_runner(session_func)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]

        captured_envs: list[dict[str, str]] = []

        class FakeProc:
            returncode = 0

            def communicate(self) -> tuple[bytes, bytes]:
                return b"", b""

            def wait(self) -> int:
                return 0

        def fake_popen(_args: Any, **kwargs: Any) -> FakeProc:
            captured_envs.append(dict(kwargs["env"]))
            return FakeProc()

        with mock.patch("nox.popen.subprocess.Popen", fake_popen):
            result = runner.execute()

        assert result.status == nox.sessions.Status.SUCCESS, result.reason
        assert len(captured_envs) == 1
        child_env = captured_envs[0]
        assert child_env[SECRET] == "pip-credential"
        assert MISSING not in child_env
        # Other normal variables (PATH etc.) are still present.
        assert "PATH" in child_env

    def test_unpermitted_install_strips_before_popen(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(SECRET, "pip-credential")

        @nox.session(install_only_env=(SECRET,))
        def session_func(session: nox.Session) -> None:
            session.install("some-private-package")

        runner = make_runner(session_func)
        cast(Any, runner.venv).bin_paths = [make_python_bin_dir(tmp_path)]
        captured_envs: list[dict[str, Any]] = []

        class FakeProc:
            returncode = 0

            def communicate(self) -> tuple[bytes, bytes]:
                return b"", b""

            def wait(self) -> int:
                return 0

        def fake_popen(_args: Any, **kwargs: Any) -> FakeProc:
            captured_envs.append(dict(kwargs["env"]))
            return FakeProc()

        with mock.patch("nox.popen.subprocess.Popen", fake_popen):
            result = runner.execute()

        assert result.status == nox.sessions.Status.SUCCESS, result.reason
        assert len(captured_envs) == 1
        assert SECRET not in captured_envs[0]


# ---------------------------------------------------------------------------
# Permit lifecycle and concurrency (Session-level, fast real commands)
# ---------------------------------------------------------------------------


class TestPermitLifecycle:
    def test_install_env_unavailable_on_disabled_session(self) -> None:
        session, _runner, _guard = make_session_with_guard(names=())
        # A guard with no names is never created by the runner; simulate the
        # default state instead.
        session._runner.install_only_guard = None
        with pytest.raises(ValueError, match="install_only_env"):
            session.install_env()

    def test_permit_delivers_and_is_one_time(self) -> None:
        session, _runner, guard = make_session_with_guard(
            values={SECRET: "captured-value"}
        )
        permit = session.install_env()
        assert isinstance(permit, InstallEnvPermit)

        out = session.run_install(*echo_env(SECRET), silent=True, install_env=permit)
        assert isinstance(out, str)
        assert out.strip() == "captured-value"

        with pytest.raises(ValueError, match="already been used"):
            session.run_install(*echo_env(SECRET), silent=True, install_env=permit)

    def test_run_always_accepts_permit(self) -> None:
        session, _runner, _guard = make_session_with_guard(
            values={SECRET: "always-value"}
        )
        permit = session.install_env()
        out = session.run_always(*echo_env(SECRET), silent=True, install_env=permit)
        assert isinstance(out, str)
        assert out.strip() == "always-value"

    @pytest.mark.parametrize("forged", [object(), "not-a-permit", 12345, None])
    def test_forged_permit_rejected(self, forged: Any) -> None:
        session, _runner, _guard = make_session_with_guard()
        if forged is None:
            # None means "no permit" and is allowed on run_install.
            return
        with pytest.raises(ValueError, match="permit"):
            session.run_install(*echo_env(SECRET), silent=True, install_env=forged)

    def test_permit_from_other_execution_rejected(self) -> None:
        session_a, _runner_a, guard_a = make_session_with_guard(
            values={SECRET: "session-a"}
        )
        session_b, _runner_b, _guard_b = make_session_with_guard(
            values={SECRET: "session-b"}
        )
        permit_a = session_a.install_env()

        with pytest.raises(ValueError, match="not valid for this session"):
            session_b.run_install(*echo_env(SECRET), silent=True, install_env=permit_a)

        # The permit still works in its own session.
        out = session_a.run_install(
            *echo_env(SECRET), silent=True, install_env=permit_a
        )
        assert isinstance(out, str)
        assert out.strip() == "session-a"

    def test_permit_after_execution_ended_rejected(self) -> None:
        session, _runner, guard = make_session_with_guard(
            values={SECRET: "ended-value"}
        )
        permit = session.install_env()
        guard.close()

        with pytest.raises(ValueError, match="executing|ended"):
            session.install_env()

        with pytest.raises(ValueError, match="already ended"):
            session.run_install(*echo_env(SECRET), silent=True, install_env=permit)

    def test_missing_program_keeps_permit_reusable(self) -> None:
        session, _runner, _guard = make_session_with_guard(
            values={SECRET: "still-usable"}
        )
        permit = session.install_env()

        with pytest.raises(nox.command.CommandFailed):
            session.run_install(
                "definitely-not-a-real-nox-command-xyz", install_env=permit
            )

        out = session.run_install(*echo_env(SECRET), silent=True, install_env=permit)
        assert isinstance(out, str)
        assert out.strip() == "still-usable"

    def test_pre_launch_popen_error_keeps_permit_reusable(self) -> None:
        session, _runner, _guard = make_session_with_guard(
            values={SECRET: "retry-value"}
        )
        permit = session.install_env()

        with mock.patch(
            "nox.popen.subprocess.Popen",
            side_effect=PermissionError("denied"),
        ), pytest.raises(PermissionError):
            session.run_install(*echo_env(SECRET), silent=True, install_env=permit)

        out = session.run_install(*echo_env(SECRET), silent=True, install_env=permit)
        assert isinstance(out, str)
        assert out.strip() == "retry-value"

    def test_concurrent_same_permit_starts_at_most_one(self) -> None:
        session, _runner, _guard = make_session_with_guard()
        permit = session.install_env()

        popen_calls = threading.Lock()
        call_count = 0
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        class BlockingProc:
            returncode = 0

            def communicate(self) -> tuple[bytes, bytes]:
                entered.set()
                release.wait(10)
                return b"", b""

            def wait(self) -> int:
                return 0

        def fake_popen(*args: Any, **kwargs: Any) -> BlockingProc:
            nonlocal call_count
            with popen_calls:
                call_count += 1
            return BlockingProc()

        def worker() -> None:
            try:
                session.run_install(
                    PYTHON, "-c", "pass", silent=True, install_env=permit
                )
            except BaseException as exc:  # pragma: no cover - recorded below
                errors.append(exc)

        with mock.patch("nox.popen.subprocess.Popen", fake_popen):
            thread = threading.Thread(target=worker)
            thread.start()
            assert entered.wait(5)

            # While the first subprocess is running, reusing the same permit
            # must fail immediately in the calling thread.
            with pytest.raises(ValueError, match="permit"):
                session.run_install(
                    PYTHON, "-c", "pass", silent=True, install_env=permit
                )

            release.set()
            thread.join(5)
            assert not thread.is_alive()

        assert not errors
        assert call_count == 1

        # The permit was consumed by the successful launch.
        with pytest.raises(ValueError, match="already been used"):
            session.run_install(*echo_env(SECRET), silent=True, install_env=permit)

    def test_other_permit_and_no_permit_can_run_concurrently(self) -> None:
        session, _runner, _guard = make_session_with_guard()
        permit_a = session.install_env()
        permit_b = session.install_env()

        started: list[threading.Event] = []
        releases: list[threading.Event] = []
        registry_lock = threading.Lock()
        errors: list[BaseException] = []

        class BlockingProc:
            def __init__(
                self, started_event: threading.Event, release_event: threading.Event
            ) -> None:
                self._started = started_event
                self._release = release_event
                self.returncode = 0

            def communicate(self) -> tuple[bytes, bytes]:
                self._started.set()
                self._release.wait(10)
                return b"", b""

            def wait(self) -> int:
                return 0

        def fake_popen(*args: Any, **kwargs: Any) -> BlockingProc:
            started_event = threading.Event()
            release_event = threading.Event()
            with registry_lock:
                started.append(started_event)
                releases.append(release_event)
            return BlockingProc(started_event, release_event)

        def run(permit: InstallEnvPermit | None) -> None:
            try:
                session.run_install(
                    PYTHON, "-c", "pass", silent=True, install_env=permit
                )
            except BaseException as exc:  # pragma: no cover - recorded
                errors.append(exc)

        threads = [
            threading.Thread(target=run, args=(permit_a,)),
            threading.Thread(target=run, args=(permit_b,)),
            threading.Thread(target=run, args=(None,)),
        ]
        with mock.patch("nox.popen.subprocess.Popen", fake_popen):
            for thread in threads:
                thread.start()

            # All three launches (two distinct permits + no permit) must reach
            # the launch layer and start their blocking processes.
            deadline = time.monotonic() + 15
            while True:
                with registry_lock:
                    launched = len(started)
                if launched >= 3 or time.monotonic() > deadline:
                    break
                time.sleep(0.02)
            with registry_lock:
                assert len(started) == 3
            for event in started:
                assert event.wait(5)

            # Reusing permit A while its child runs is rejected.
            with pytest.raises(ValueError, match="permit"):
                session.run_install(
                    PYTHON, "-c", "pass", silent=True, install_env=permit_a
                )

            for event in releases:
                event.set()
            for thread in threads:
                thread.join(5)
                assert not thread.is_alive()

        assert errors == []

    def test_racing_same_permit_exactly_one_launch(self) -> None:
        session, _runner, _guard = make_session_with_guard()
        permit = session.install_env()

        popen_count = 0
        count_lock = threading.Lock()
        successes: list[int] = []
        value_errors = 0

        class QuickProc:
            returncode = 0

            def communicate(self) -> tuple[bytes, bytes]:
                return b"", b""

            def wait(self) -> int:
                return 0

        def fake_popen(*args: Any, **kwargs: Any) -> QuickProc:
            nonlocal popen_count
            with count_lock:
                popen_count += 1
            return QuickProc()

        barrier = threading.Barrier(8)

        def worker(index: int) -> None:
            nonlocal value_errors
            barrier.wait()
            try:
                session.run_install(*echo_env(SECRET), silent=True, install_env=permit)
                successes.append(index)
            except ValueError:
                value_errors += 1

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        with mock.patch("nox.popen.subprocess.Popen", fake_popen):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

        assert popen_count == 1
        assert len(successes) == 1
        assert value_errors == 7

    def test_no_install_skip_does_not_consume_permit(self) -> None:
        session, runner, _guard = make_session_with_guard(values={SECRET: "after-skip"})
        runner.global_config.no_install = True
        cast(Any, runner.venv)._reused = True

        permit = session.install_env()

        # Both install and run_install take their original --no-install skip
        # path because the virtualenv is reused. The install call returns
        # None from its skip branch; the permit must remain usable afterwards.
        session.install("some-package", install_env=permit)
        run_install_result = session.run_install(
            "python", "-m", "pip", "install", "some-package", install_env=permit
        )
        assert run_install_result is None

        # The permit was never claimed and remains usable once the skip
        # conditions no longer apply.
        runner.global_config.no_install = False
        cast(Any, runner.venv)._reused = False
        out = session.run_install(*echo_env(SECRET), silent=True, install_env=permit)
        assert isinstance(out, str)
        assert out.strip() == "after-skip"


class TestPopenGuardStripping:
    """The launch chokepoint strips guarded vars for env=None callers
    (virtualenv creation/check) and explicit env mappings alike."""

    def test_env_none_inherits_filtered_outer_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(SECRET, "outer-secret")
        monkeypatch.setenv(OTHER, "outer-other")
        guard = InstallOnlyEnvGuard((SECRET,))

        with nox._install_env.install_only_env_scope(guard):
            return_code, output = nox.popen.popen(echo_env(SECRET), silent=True)
            assert return_code == 0
            assert output.strip() == "<absent>"

            return_code, output = nox.popen.popen(echo_env(OTHER), silent=True)
            assert return_code == 0
            assert output.strip() == "outer-other"

        assert nox._install_env.get_active_guard() is None
        assert not guard.is_active()

    def test_explicit_env_mapping_is_stripped(self) -> None:
        guard = InstallOnlyEnvGuard((SECRET,))
        env = {**os.environ, SECRET: "mapping-secret"}

        with nox._install_env.install_only_env_scope(guard):
            return_code, output = nox.popen.popen(
                echo_env(SECRET), env=env, silent=True
            )

        assert return_code == 0
        assert output.strip() == "<absent>"
        # The caller's mapping is untouched.
        assert env[SECRET] == "mapping-secret"

    def test_permit_path_through_popen_delivers_snapshot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(SECRET, "snapshot-value")
        guard = InstallOnlyEnvGuard((SECRET,))
        permit = guard.issue_permit()

        with nox._install_env.install_only_env_scope(guard):
            return_code, output = nox.popen.popen(
                echo_env(SECRET),
                env={**os.environ, SECRET: "overridden"},
                silent=True,
                install_permit=permit,
            )

        assert return_code == 0
        assert output.strip() == "snapshot-value"
        assert permit._state == InstallEnvPermit._STATE_USED


# ---------------------------------------------------------------------------
# Full CLI / Noxfile integration
# ---------------------------------------------------------------------------


class TestNoxfileIntegration:
    def test_noxfile_recipe_end_to_end(self, tmp_path: Path) -> None:
        noxfile = tmp_path / "noxfile.py"
        noxfile.write_text(
            """
from __future__ import annotations
import nox

@nox.session(install_only_env=("PRIVATE_TOKEN",), venv_backend="virtualenv")
def demo(session: nox.Session) -> None:
    absent = session.run(
        "python", "-c",
        "import os; print(os.environ.get('PRIVATE_TOKEN', '<absent>'))",
        silent=True,
    )
    assert absent.strip() == "<absent>", absent

    permit = session.install_env()
    delivered = session.run_install(
        "python", "-c",
        "import os; print(os.environ['PRIVATE_TOKEN'])",
        silent=True,
        install_env=permit,
    )
    assert delivered.strip() == "ci-secret-token", delivered

    try:
        session.run_install("python", "-c", "pass", install_env=permit)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("permit reuse must be rejected")
""",
            encoding="utf-8",
        )

        env = dict(os.environ)
        env["PRIVATE_TOKEN"] = "ci-secret-token"  # noqa: S105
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
                "demo",
                "--non-interactive",
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=300,
            check=False,
        )
        assert job.returncode == 0, job.stderr

    def test_unsupported_backend_fails_before_subprocess(self, tmp_path: Path) -> None:
        noxfile = tmp_path / "noxfile_gate.py"
        noxfile.write_text(
            """
from __future__ import annotations
import nox

@nox.session(install_only_env=("PRIVATE_TOKEN",), venv_backend="venv")
def gated(session: nox.Session) -> None:
    raise AssertionError("session body must not run")
""",
            encoding="utf-8",
        )

        env = dict(os.environ)
        env["PRIVATE_TOKEN"] = "ci-secret-token"  # noqa: S105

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
                "gated",
                "--non-interactive",
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        assert job.returncode == 1
        assert "install_only_env" in job.stderr
        assert "virtualenv" in job.stderr
