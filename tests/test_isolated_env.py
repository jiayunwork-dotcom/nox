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

"""Tests for the ``--isolated-envdirs`` command-line option."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import nox
import nox._decorators
import nox._isolated_env
import nox.manifest
import nox.registry
import nox.sessions
import nox.virtualenv
from nox import _options
from nox._isolated_env import (
    IsolatedEnvdir,
    IsolatedEnvdirsError,
    compute_isolated_envdir,
    isolated_envdir_name,
    prepare_isolated_envdir,
)


@pytest.fixture(autouse=True)
def clean_registry() -> Any:
    nox.registry._REGISTRY.clear()
    yield
    nox.registry._REGISTRY.clear()


def make_func(body: Any = None, **kwargs: Any) -> nox._decorators.Func:
    """Build a real ``Func`` so runner/execute tests get genuine attributes."""
    if body is None:

        def body(_session: nox.Session) -> None:
            pass

    return nox._decorators.Func(body, **kwargs)


def make_runner(
    func: Any,
    *,
    name: str = "cheese list",
    signatures: list[str] | None = None,
    envdir: str = "envdir",
    noxfile: str | None = None,
    isolated_envdirs: bool = True,
    reuse_venv: str = "no",
    no_install: bool = False,
) -> nox.sessions.SessionRunner:
    return nox.sessions.SessionRunner(
        name=name,
        signatures=signatures if signatures is not None else [name],
        func=func,
        global_config=_options.options.namespace(
            noxfile=noxfile or os.path.join(os.getcwd(), "noxfile.py"),
            envdir=envdir,
            posargs=[],
            reuse_venv=reuse_venv,
            no_install=no_install,
            isolated_envdirs=isolated_envdirs,
            error_on_missing_interpreters=False,
        ),
        manifest=mock.create_autospec(nox.manifest.Manifest),
    )


def fake_command_run(cmd: Any, *args: Any, **kwargs: Any) -> bool:
    """Pretend to run commands; materialize virtualenvs when asked to create one."""
    if isinstance(cmd, (list, tuple)) and "-m" in cmd and "virtualenv" in cmd:
        location = Path(cmd[cmd.index("virtualenv") + 1])
        location.mkdir(parents=True, exist_ok=True)
        location.joinpath("pyvenv.cfg").write_text(
            "virtualenv = 20.50.0\n", encoding="utf-8"
        )
    return True


def venv_creations(command_run: mock.Mock) -> list[Any]:
    """Return the virtualenv-creation commands a mocked run recorded."""
    return [
        call.args[0]
        for call in command_run.call_args_list
        if "virtualenv" in call.args[0]
    ]


def pip_installs(command_run: mock.Mock) -> list[Any]:
    """Return the pip-install commands a mocked run recorded."""
    return [
        call.args[0] for call in command_run.call_args_list if "pip" in call.args[0]
    ]


# ---------------------------------------------------------------------------
# Directory naming
# ---------------------------------------------------------------------------


class TestIsolatedEnvdirName:
    def test_space_and_dash_sessions_do_not_collide(self) -> None:
        # The legacy layout folds both names into one directory; the isolated
        # layout must not.
        legacy_space = nox.sessions._normalize_path(".nox", "cheese list")
        legacy_dash = nox.sessions._normalize_path(".nox", "cheese-list")
        assert legacy_space == legacy_dash

        noxfile = os.path.join(os.sep, "repo", "noxfile.py")
        isolated_space = isolated_envdir_name(noxfile, "cheese list")
        isolated_dash = isolated_envdir_name(noxfile, "cheese-list")
        assert isolated_space != isolated_dash

    def test_name_is_deterministic(self) -> None:
        noxfile = os.path.join(os.sep, "repo", "noxfile.py")
        first = isolated_envdir_name(noxfile, "tests-3.12(django='2.0')")
        second = isolated_envdir_name(noxfile, "tests-3.12(django='2.0')")
        assert first == second

    def test_name_keeps_readable_slug(self) -> None:
        noxfile = os.path.join(os.sep, "repo", "noxfile.py")
        name = isolated_envdir_name(noxfile, "cheese list")
        assert re.fullmatch(r"cheese-list-[0-9a-f]{16}", name)

    def test_name_falls_back_when_signature_has_no_slug(self) -> None:
        noxfile = os.path.join(os.sep, "repo", "noxfile.py")
        name = isolated_envdir_name(noxfile, "!!!")
        assert re.fullmatch(r"session-[0-9a-f]{16}", name)

    def test_different_noxfiles_get_different_names(self) -> None:
        one = isolated_envdir_name(os.path.join(os.sep, "one", "noxfile.py"), "t")
        two = isolated_envdir_name(os.path.join(os.sep, "two", "noxfile.py"), "t")
        assert one != two

    def test_parametrized_signatures_get_different_names(self) -> None:
        noxfile = os.path.join(os.sep, "repo", "noxfile.py")
        cheddar = isolated_envdir_name(noxfile, "cheese list(cheese='cheddar')")
        brie = isolated_envdir_name(noxfile, "cheese list(cheese='brie')")
        assert cheddar != brie

    def test_symlinked_noxfile_resolves_to_same_directory(self, tmp_path: Path) -> None:
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        noxfile = real_dir / "noxfile.py"
        noxfile.write_text("", encoding="utf-8")
        link_dir = tmp_path / "link"
        link_dir.symlink_to(real_dir)

        via_real = compute_isolated_envdir(
            str(tmp_path / "envs"), str(noxfile), "cheese list"
        )
        via_link = compute_isolated_envdir(
            str(tmp_path / "envs"), str(link_dir / "noxfile.py"), "cheese list"
        )
        assert via_real == via_link


class TestRunnerEnvdir:
    def test_envdir_unchanged_without_option(self) -> None:
        runner = make_runner(make_func(), isolated_envdirs=False)
        assert runner.envdir == nox.sessions._normalize_path(
            "envdir", runner.friendly_name
        )

    def test_envdir_isolated_with_option(self) -> None:
        runner = make_runner(make_func())
        expected = compute_isolated_envdir(
            "envdir", runner.global_config.noxfile, "cheese list"
        )
        assert runner.envdir == expected

    def test_colliding_sessions_get_distinct_envdirs(self) -> None:
        space = make_runner(make_func(), name="cheese list")
        dash = make_runner(make_func(), name="cheese-list")

        # Same folded directory without the option, ...
        assert nox.sessions._normalize_path(
            "envdir", space.friendly_name
        ) == nox.sessions._normalize_path("envdir", dash.friendly_name)
        # ... different directories with it.
        assert space.envdir != dash.envdir

    def test_envdir_does_not_depend_on_selection(self) -> None:
        # However the session was selected (any -s spelling, alone or next to
        # other sessions), the runner's expanded signature is the same, so the
        # directory is the same.
        selected_by_name = make_runner(
            make_func(), name="tests", signatures=["tests", "tests-3.12"]
        )
        selected_by_signature = make_runner(
            make_func(), name="tests", signatures=["tests", "tests-3.12"]
        )
        assert selected_by_name.envdir == selected_by_signature.envdir

    def test_create_tmp_inside_isolated_envdir(self, tmp_path: Path) -> None:
        runner = make_runner(make_func(), envdir=str(tmp_path / "envs"))
        runner.venv = mock.Mock(spec=nox.virtualenv.VirtualEnv, env={})
        session = nox.sessions.Session(runner=runner)
        tmpdir = session.create_tmp()
        assert tmpdir == os.path.join(runner.envdir, "tmp")
        assert Path(tmpdir).is_dir()


# ---------------------------------------------------------------------------
# Platform / backend gate
# ---------------------------------------------------------------------------


class TestGate:
    def test_disabled_by_default(self) -> None:
        runner = make_runner(make_func(), isolated_envdirs=False)
        assert (
            prepare_isolated_envdir(
                runner.global_config, runner.func, runner.friendly_name
            )
            is None
        )

    def test_enabled_builds_guard(self, tmp_path: Path) -> None:
        runner = make_runner(
            make_func(),
            envdir=str(tmp_path / "envs"),
            noxfile=str(tmp_path / "noxfile.py"),
        )
        guard = prepare_isolated_envdir(
            runner.global_config, runner.func, runner.friendly_name
        )
        assert isinstance(guard, IsolatedEnvdir)
        assert guard.path == os.path.abspath(runner.envdir)

    @pytest.mark.parametrize("platform", ["darwin", "win32"])
    def test_non_linux_rejected(
        self, monkeypatch: pytest.MonkeyPatch, platform: str
    ) -> None:
        monkeypatch.setattr(nox._isolated_env, "_PLATFORM", platform)
        runner = make_runner(make_func())
        with pytest.raises(IsolatedEnvdirsError, match="Linux"):
            prepare_isolated_envdir(
                runner.global_config, runner.func, runner.friendly_name
            )

    @pytest.mark.parametrize(
        ("backend", "python_value"),
        [
            ("venv", None),
            ("uv", None),
            ("conda", None),
            ("none", None),
            (None, False),
        ],
    )
    def test_non_virtualenv_backend_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        backend: str | None,
        python_value: Any,
    ) -> None:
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
        func = make_func(venv_backend=backend, python=python_value)
        runner = make_runner(func)
        with pytest.raises(IsolatedEnvdirsError, match="virtualenv"):
            prepare_isolated_envdir(
                runner.global_config, runner.func, runner.friendly_name
            )

    def test_virtualenv_fallback_chain_accepted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # "uv" is not installed, so the chain falls back to "virtualenv".
        monkeypatch.setattr(
            nox.virtualenv,
            "OPTIONAL_VENVS",
            {**nox.virtualenv.OPTIONAL_VENVS, "uv": False},
        )
        func = make_func(venv_backend="uv|virtualenv")
        runner = make_runner(func)
        guard = prepare_isolated_envdir(
            runner.global_config, runner.func, runner.friendly_name
        )
        assert isinstance(guard, IsolatedEnvdir)

    def test_execute_fails_before_venv_and_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(nox._isolated_env, "_PLATFORM", "darwin")
        body = mock.Mock()
        runner = make_runner(make_func(body))
        runner._create_venv = mock.Mock()  # type: ignore[method-assign]

        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        assert result.reason is not None
        assert "Linux" in result.reason
        runner._create_venv.assert_not_called()
        body.assert_not_called()

    def test_execute_rejects_non_virtualenv_backend_before_venv(self) -> None:
        body = mock.Mock()
        runner = make_runner(make_func(body, venv_backend="venv"))
        runner._create_venv = mock.Mock()  # type: ignore[method-assign]

        result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        assert result.reason is not None
        assert "virtualenv" in result.reason
        runner._create_venv.assert_not_called()
        body.assert_not_called()


# ---------------------------------------------------------------------------
# Ownership records
# ---------------------------------------------------------------------------


def make_guard(
    tmp_path: Path,
    signature: str = "cheese list",
    noxfile: str | None = None,
) -> IsolatedEnvdir:
    return IsolatedEnvdir(
        envdir=str(tmp_path / "envs"),
        noxfile=noxfile or str(tmp_path / "noxfile.py"),
        signature=signature,
    )


class TestOwnership:
    def test_acquire_writes_record_but_not_envdir(self, tmp_path: Path) -> None:
        guard = make_guard(tmp_path)
        with guard:
            record_path = Path(guard._marker_path)
            assert record_path.is_file()
            record = json.loads(record_path.read_text(encoding="utf-8"))
            assert record == {
                "version": 1,
                "noxfile": os.path.realpath(tmp_path / "noxfile.py"),
                "session": "cheese list",
            }
            # The environment directory itself is left to the virtualenv
            # creation logic.
            assert not Path(guard.path).exists()

    def test_reacquire_after_release(self, tmp_path: Path) -> None:
        guard = make_guard(tmp_path)
        with guard:
            Path(guard.path).mkdir(parents=True)
        with guard:
            pass

    def test_existing_directory_without_record_refused(self, tmp_path: Path) -> None:
        guard = make_guard(tmp_path)
        legacy = Path(guard.path)
        legacy.mkdir(parents=True)
        sentinel = legacy / "sentinel.txt"
        sentinel.write_text("do not touch", encoding="utf-8")

        with pytest.raises(IsolatedEnvdirsError, match="ownership"):
            guard.acquire()
        guard.release()

        # The directory of unknown ownership is left completely untouched.
        assert sentinel.read_text(encoding="utf-8") == "do not touch"

    def test_existing_directory_with_corrupt_record_refused(
        self, tmp_path: Path
    ) -> None:
        guard = make_guard(tmp_path)
        Path(guard.path).mkdir(parents=True)
        Path(guard._marker_path).parent.mkdir(parents=True, exist_ok=True)
        Path(guard._marker_path).write_text("not json", encoding="utf-8")

        with pytest.raises(IsolatedEnvdirsError, match="ownership"):
            guard.acquire()
        guard.release()

    def test_existing_directory_with_foreign_record_refused(
        self, tmp_path: Path
    ) -> None:
        guard = make_guard(tmp_path)
        Path(guard.path).mkdir(parents=True)
        Path(guard._marker_path).parent.mkdir(parents=True, exist_ok=True)
        Path(guard._marker_path).write_text(
            json.dumps(
                {
                    "version": 1,
                    "noxfile": "/somewhere/else/noxfile.py",
                    "session": "another session",
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(IsolatedEnvdirsError, match="does not match"):
            guard.acquire()
        guard.release()

    def test_stale_record_replaced_when_directory_is_gone(self, tmp_path: Path) -> None:
        guard = make_guard(tmp_path)
        Path(guard._marker_path).parent.mkdir(parents=True, exist_ok=True)
        Path(guard._marker_path).write_text(
            json.dumps(
                {
                    "version": 1,
                    "noxfile": "/somewhere/else/noxfile.py",
                    "session": "another session",
                }
            ),
            encoding="utf-8",
        )

        with guard:
            record = json.loads(Path(guard._marker_path).read_text(encoding="utf-8"))
            assert record["session"] == "cheese list"

    def test_unwritable_metadata_dir_fails_before_env_creation(
        self, tmp_path: Path
    ) -> None:
        guard = make_guard(tmp_path)
        # A regular file where the metadata directory should be.
        Path(guard._metadata_dir).parent.mkdir(parents=True)
        Path(guard._metadata_dir).write_text("blocked", encoding="utf-8")

        with pytest.raises(IsolatedEnvdirsError, match="lock"):
            guard.acquire()
        guard.release()

        assert not Path(guard.path).exists()

    def test_failed_record_write_fails_before_env_creation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guard = make_guard(tmp_path)
        monkeypatch.setattr(
            os,
            "replace",
            mock.Mock(side_effect=OSError("disk is full")),
        )

        with pytest.raises(IsolatedEnvdirsError, match="Cannot record"):
            guard.acquire()
        guard.release()

        assert not Path(guard.path).exists()

    def test_failed_lock_fails_before_env_creation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import fcntl

        guard = make_guard(tmp_path)
        monkeypatch.setattr(
            fcntl,
            "flock",
            mock.Mock(side_effect=OSError("no locks available")),
        )

        with pytest.raises(IsolatedEnvdirsError, match="Cannot lock"):
            guard.acquire()
        guard.release()

        assert not Path(guard.path).exists()


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


class TestLocking:
    def test_same_ownership_waits_for_first_process(self, tmp_path: Path) -> None:
        first = make_guard(tmp_path)
        second = make_guard(tmp_path)
        first.acquire()
        assert first._lock_fd is not None

        acquired = threading.Event()

        def acquire_second() -> None:
            second.acquire()
            acquired.set()

        waiter = threading.Thread(target=acquire_second, daemon=True)
        waiter.start()
        try:
            # The second guard cannot proceed while the first holds the lock.
            assert not acquired.wait(0.5)
            first.release()
            assert acquired.wait(10)
        finally:
            first.release()
            waiter.join(10)
            second.release()

    def test_lock_released_when_holder_exits(self, tmp_path: Path) -> None:
        guard = make_guard(tmp_path)
        Path(guard._metadata_dir).mkdir(parents=True)
        # Simulate a Nox process (and its children) exiting while holding the
        # lock: the kernel releases the flock when the file descriptor closes.
        subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import fcntl, os; "
                    f"fd = os.open({guard._lock_path!r}, os.O_RDWR | os.O_CREAT); "
                    "fcntl.flock(fd, fcntl.LOCK_EX); "
                    "os._exit(0)"
                ),
            ],
            check=True,
        )

        # Acquiring now must not block on the stale lock.
        with guard:
            pass

    def test_different_ownerships_do_not_block_each_other(self, tmp_path: Path) -> None:
        first = make_guard(tmp_path, signature="cheese list")
        second = make_guard(tmp_path, signature="cheese-list")
        first.acquire()
        try:
            # Different ownership -> different lock -> no waiting.
            with second:
                pass
        finally:
            first.release()

    def test_double_acquire_rejected(self, tmp_path: Path) -> None:
        guard = make_guard(tmp_path)
        guard.acquire()
        try:
            with pytest.raises(IsolatedEnvdirsError, match="already locked"):
                guard.acquire()
        finally:
            guard.release()


# ---------------------------------------------------------------------------
# Execution through SessionRunner.execute
# ---------------------------------------------------------------------------


class TestExecute:
    def test_execute_uses_isolated_envdir(self, tmp_path: Path) -> None:
        func = make_func()
        runner = make_runner(
            func,
            envdir=str(tmp_path / "envs"),
            noxfile=str(tmp_path / "noxfile.py"),
        )

        with mock.patch("nox.command.run", side_effect=fake_command_run):
            result = runner.execute()

        assert result.status == nox.sessions.Status.SUCCESS
        assert runner.venv is not None
        assert runner.venv.location == os.path.abspath(runner.envdir)
        assert runner.envdir != nox.sessions._normalize_path(
            str(tmp_path / "envs"), "cheese list"
        )
        # The ownership record was written and the lock released.
        record = json.loads(
            Path(
                tmp_path
                / "envs"
                / ".isolated-envdirs"
                / f"{Path(runner.envdir).name}.json"
            ).read_text(encoding="utf-8")
        )
        assert record["session"] == "cheese list"

    def test_execute_releases_lock_on_session_failure(self, tmp_path: Path) -> None:
        def body(_session: nox.Session) -> None:
            msg = "boom"
            raise RuntimeError(msg)

        runner = make_runner(
            make_func(body),
            envdir=str(tmp_path / "envs"),
            noxfile=str(tmp_path / "noxfile.py"),
        )
        with mock.patch("nox.command.run", side_effect=fake_command_run):
            result = runner.execute()
        assert result.status == nox.sessions.Status.FAILED

        # The lock was released, so a later run of the same session proceeds.
        guard = IsolatedEnvdir(
            envdir=str(tmp_path / "envs"),
            noxfile=str(tmp_path / "noxfile.py"),
            signature="cheese list",
        )
        with guard:
            pass

    def test_reused_owned_env_skips_install_with_no_install(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NOX_ENABLE_STALENESS_CHECK", raising=False)

        def body(session: nox.Session) -> None:
            session.install("some-package")
            session.run_install("python", "-c", "pass")

        envdir = str(tmp_path / "envs")
        noxfile = str(tmp_path / "noxfile.py")

        with mock.patch("nox.command.run", side_effect=fake_command_run) as command_run:
            # First run: the environment is created, so install must happen
            # even though --no-install is set.
            first = make_runner(
                make_func(body),
                envdir=envdir,
                noxfile=noxfile,
                reuse_venv="yes",
                no_install=True,
            )
            assert first.execute().status == nox.sessions.Status.SUCCESS
            assert first.venv is not None
            assert not first.venv._reused
            assert pip_installs(command_run)

            command_run.reset_mock()

            # Second run: the owned, compatible environment is reused, so
            # --no-install skips both install and run_install.
            second = make_runner(
                make_func(body),
                envdir=envdir,
                noxfile=noxfile,
                reuse_venv="yes",
                no_install=True,
            )
            assert second.execute().status == nox.sessions.Status.SUCCESS
            assert second.venv is not None
            assert second.venv._reused
            assert not command_run.call_args_list

    def test_fresh_env_installs_despite_no_install(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NOX_ENABLE_STALENESS_CHECK", raising=False)

        def body(session: nox.Session) -> None:
            session.install("some-package")

        with mock.patch("nox.command.run", side_effect=fake_command_run) as command_run:
            runner = make_runner(
                make_func(body),
                envdir=str(tmp_path / "envs"),
                noxfile=str(tmp_path / "noxfile.py"),
                reuse_venv="no",
                no_install=True,
            )
            assert runner.execute().status == nox.sessions.Status.SUCCESS

        assert pip_installs(command_run)

    def test_execute_refuses_unknown_ownership_before_venv(
        self, tmp_path: Path
    ) -> None:
        body = mock.Mock()
        runner = make_runner(
            make_func(body),
            envdir=str(tmp_path / "envs"),
            noxfile=str(tmp_path / "noxfile.py"),
        )

        # A directory with no ownership record sits at the isolated path.
        unknown = Path(runner.envdir)
        unknown.mkdir(parents=True)
        sentinel = unknown / "sentinel.txt"
        sentinel.write_text("do not touch", encoding="utf-8")

        with mock.patch("nox.command.run", side_effect=fake_command_run):
            result = runner.execute()

        assert result.status == nox.sessions.Status.FAILED
        assert result.reason is not None
        assert "ownership" in result.reason
        # Nothing ran inside the directory and it was not modified.
        body.assert_not_called()
        assert sentinel.read_text(encoding="utf-8") == "do not touch"


# ---------------------------------------------------------------------------
# End-to-end through the CLI
# ---------------------------------------------------------------------------


NOXFILE_COLLIDING = """
import pathlib

import nox

RAN = pathlib.Path({ran!r})


@nox.session(name="cheese list")
def space(session):
    session.run("python", "-c", "pass")
    RAN.write_text("space", encoding="utf-8")


@nox.session(name="cheese-list")
def dash(session):
    session.run("python", "-c", "pass")
    RAN.write_text("dash", encoding="utf-8")
"""


@pytest.fixture
def run_nox(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Any:
    # CI systems set NOXSESSION, which would become the default selection.
    monkeypatch.delenv("NOXSESSION", raising=False)

    def _run_nox(*args: str) -> tuple[int, str, str]:
        cwd = os.getcwd()
        monkeypatch.setattr(sys, "argv", ["nox", *args])
        try:
            with mock.patch("sys.exit") as sys_exit:
                nox.main()
                stdout, stderr = capsys.readouterr()
                returncode = sys_exit.call_args[0][0]
        finally:
            os.chdir(cwd)
        return returncode, stdout, stderr

    return _run_nox


def write_colliding_noxfile(tmp_path: Path) -> Path:
    noxfile = tmp_path / "noxfile.py"
    noxfile.write_text(
        NOXFILE_COLLIDING.format(ran=str(tmp_path / "ran.txt")),
        encoding="utf-8",
    )
    return noxfile


class TestCLI:
    def test_colliding_sessions_get_isolated_directories(
        self, run_nox: Any, tmp_path: Path
    ) -> None:
        noxfile = write_colliding_noxfile(tmp_path)
        envdir = tmp_path / "envs"

        with mock.patch("nox.command.run", side_effect=fake_command_run):
            returncode, _, _ = run_nox(
                "--isolated-envdirs",
                "--envdir",
                str(envdir),
                "-f",
                str(noxfile),
                "-s",
                "cheese list",
                "cheese-list",
            )

        assert returncode == 0
        isolated = [
            p.name
            for p in envdir.iterdir()
            if p.is_dir() and p.name != ".isolated-envdirs"
        ]
        assert len(isolated) == 2
        assert all(re.fullmatch(r"cheese-list-[0-9a-f]{16}", n) for n in isolated)
        # The legacy folded directory was not created or used.
        assert "cheese-list" not in isolated

    def test_default_layout_still_folds_directories(
        self, run_nox: Any, tmp_path: Path
    ) -> None:
        noxfile = write_colliding_noxfile(tmp_path)
        envdir = tmp_path / "envs"

        with mock.patch("nox.command.run", side_effect=fake_command_run):
            returncode, _, _ = run_nox(
                "--envdir",
                str(envdir),
                "-f",
                str(noxfile),
                "-s",
                "cheese list",
                "cheese-list",
            )

        assert returncode == 0
        # Regression check: without the option both sessions share one
        # folded directory, exactly as before.
        assert [p.name for p in envdir.iterdir() if p.is_dir()] == ["cheese-list"]

    def test_selection_spelling_does_not_change_directory(
        self, run_nox: Any, tmp_path: Path
    ) -> None:
        noxfile = tmp_path / "noxfile.py"
        noxfile.write_text(
            "import nox\n"
            "\n"
            "@nox.session\n"
            "@nox.parametrize('cheese', ['cheddar', 'brie'])\n"
            "def snack(session, cheese):\n"
            "    session.run('python', '-c', 'pass')\n",
            encoding="utf-8",
        )
        envdir = tmp_path / "envs"

        with mock.patch("nox.command.run", side_effect=fake_command_run):
            # Select one parametrization by its full signature, ...
            first, _, _ = run_nox(
                "--isolated-envdirs",
                "--envdir",
                str(envdir),
                "-f",
                str(noxfile),
                "-s",
                "snack(cheese='cheddar')",
            )
            # ... then select both parametrizations by the plain name. The
            # cheddar environment must land on the same directory either way.
            second, _, _ = run_nox(
                "--isolated-envdirs",
                "--envdir",
                str(envdir),
                "-f",
                str(noxfile),
                "-s",
                "snack",
            )

        assert first == second == 0
        envs = sorted(
            p.name
            for p in envdir.iterdir()
            if p.is_dir() and p.name != ".isolated-envdirs"
        )
        # One directory per expanded signature, shared across both invocations.
        assert len(envs) == 2
        assert any(name.startswith("snack-cheese-cheddar-") for name in envs)
        assert any(name.startswith("snack-cheese-brie-") for name in envs)

    def test_unsupported_backend_fails_with_nonzero_exit(
        self, run_nox: Any, tmp_path: Path
    ) -> None:
        noxfile = tmp_path / "noxfile.py"
        noxfile.write_text(
            "import nox\n"
            "\n"
            "@nox.session(venv_backend='venv')\n"
            "def tests(session):\n"
            "    raise AssertionError('session body must not run')\n",
            encoding="utf-8",
        )
        envdir = tmp_path / "envs"

        returncode, _, stderr = run_nox(
            "--isolated-envdirs",
            "--envdir",
            str(envdir),
            "-f",
            str(noxfile),
            "-s",
            "tests",
        )

        assert returncode != 0
        assert "virtualenv" in stderr
        # No environment directory was created for the session.
        assert not envdir.exists() or not [
            p for p in envdir.iterdir() if p.is_dir() and p.name != ".isolated-envdirs"
        ]

    def test_legacy_directory_is_left_alone(self, run_nox: Any, tmp_path: Path) -> None:
        noxfile = write_colliding_noxfile(tmp_path)
        envdir = tmp_path / "envs"
        legacy = envdir / "cheese-list"
        legacy.mkdir(parents=True)
        sentinel = legacy / "sentinel.txt"
        sentinel.write_text("do not touch", encoding="utf-8")

        with mock.patch("nox.command.run", side_effect=fake_command_run):
            returncode, _, _ = run_nox(
                "--isolated-envdirs",
                "--envdir",
                str(envdir),
                "-f",
                str(noxfile),
                "-s",
                "cheese list",
            )

        assert returncode == 0
        assert sentinel.read_text(encoding="utf-8") == "do not touch"

    def test_unknown_ownership_fails_with_nonzero_exit(
        self, run_nox: Any, tmp_path: Path
    ) -> None:
        noxfile = write_colliding_noxfile(tmp_path)
        envdir = tmp_path / "envs"
        envdir.mkdir()
        # Squat at the isolated path with a directory that has no record.
        squatter = Path(
            compute_isolated_envdir(str(envdir), str(noxfile), "cheese list")
        )
        squatter.mkdir()
        sentinel = squatter / "sentinel.txt"
        sentinel.write_text("do not touch", encoding="utf-8")

        with mock.patch("nox.command.run", side_effect=fake_command_run):
            returncode, _, stderr = run_nox(
                "--isolated-envdirs",
                "--envdir",
                str(envdir),
                "-f",
                str(noxfile),
                "-s",
                "cheese list",
            )

        assert returncode != 0
        assert "ownership" in stderr
        # The session function never ran and the directory is untouched.
        assert not (tmp_path / "ran.txt").exists()
        assert sentinel.read_text(encoding="utf-8") == "do not touch"

    def test_reuse_across_runs_with_reuse_flag(
        self, run_nox: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NOX_ENABLE_STALENESS_CHECK", raising=False)
        noxfile = write_colliding_noxfile(tmp_path)
        envdir = tmp_path / "envs"

        with mock.patch("nox.command.run", side_effect=fake_command_run) as command_run:
            first, _, _ = run_nox(
                "--isolated-envdirs",
                "--envdir",
                str(envdir),
                "-f",
                str(noxfile),
                "-s",
                "cheese list",
                "-R",
            )
            assert venv_creations(command_run)
            command_run.reset_mock()
            second, _, _ = run_nox(
                "--isolated-envdirs",
                "--envdir",
                str(envdir),
                "-f",
                str(noxfile),
                "-s",
                "cheese list",
                "-R",
            )

        assert first == second == 0
        # The second run reused the environment: it was not recreated.
        assert not venv_creations(command_run)
        envs = [
            p for p in envdir.iterdir() if p.is_dir() and p.name != ".isolated-envdirs"
        ]
        assert len(envs) == 1


# ---------------------------------------------------------------------------
# Concurrency between Nox processes
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_concurrent_processes_are_serialized(tmp_path: Path) -> None:
    events = tmp_path / "events.log"
    noxfile = tmp_path / "noxfile.py"
    noxfile.write_text(
        "import os\n"
        "import pathlib\n"
        "import time\n"
        "\n"
        "import nox\n"
        "\n"
        f"EVENTS = pathlib.Path({str(events)!r})\n"
        "\n"
        "\n"
        "@nox.session\n"
        "def slow(session):\n"
        "    with EVENTS.open('a', encoding='utf-8') as f:\n"
        "        f.write(f'start {os.getpid()}\\n')\n"
        "    time.sleep(2)\n"
        "    with EVENTS.open('a', encoding='utf-8') as f:\n"
        "        f.write(f'end {os.getpid()}\\n')\n",
        encoding="utf-8",
    )
    envdir = tmp_path / "envs"

    cmd = [
        sys.executable,
        "-m",
        "nox",
        "--isolated-envdirs",
        "--envdir",
        str(envdir),
        "-f",
        str(noxfile),
        "-s",
        "slow",
        "--no-color",
    ]
    first = subprocess.Popen(cmd, cwd=tmp_path, stderr=subprocess.DEVNULL)
    # Stagger the second process so it (very likely) arrives while the first
    # holds the lock; the assertion below is order-agnostic either way.
    time.sleep(0.5)
    second = subprocess.Popen(cmd, cwd=tmp_path, stderr=subprocess.DEVNULL)
    try:
        assert first.wait(timeout=120) == 0
        assert second.wait(timeout=120) == 0
    finally:
        first.kill()
        second.kill()

    # The two sessions never overlapped: each "start" is followed by its own
    # "end" before the other process may start.
    lines = events.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    active: str | None = None
    for line in lines:
        verb, _, pid = line.partition(" ")
        if verb == "start":
            assert active is None, f"sessions overlapped: {lines}"
            active = pid
        else:
            assert active == pid
            active = None
    assert active is None
