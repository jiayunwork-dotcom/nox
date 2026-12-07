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

"""Support for ``install_only_env`` session configuration.

When a session is decorated with ``install_only_env=("VAR", ...)``, the named
environment variables (typically credentials for a private package index) are
captured from the outer environment once, before the virtual environment is
created or checked. They are then removed from the environment of every
subprocess launched by the session -- including virtualenv creation and
checking, :meth:`~nox.sessions.Session.run`,
:meth:`~nox.sessions.Session.run_install` and unpermitted
:meth:`~nox.sessions.Session.install` calls.

The captured values can only be delivered to a single install command at a
time through a one-time :class:`InstallEnvPermit` obtained from
:meth:`nox.sessions.Session.install_env`.
"""

from __future__ import annotations

import contextlib
import os
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

__all__ = [
    "InstallEnvPermit",
    "InstallOnlyEnvGuard",
    "install_only_env_scope",
    "prepare_install_only_guard",
    "validate_install_only_env",
]


def __dir__() -> list[str]:
    return __all__


def validate_install_only_env(
    install_only_env: Sequence[str] | tuple[str, ...] | None,
) -> tuple[str, ...] | None:
    """Validate and normalize the ``install_only_env`` decorator argument.

    ``None`` disables the feature. Otherwise the value must be a non-empty
    tuple of distinct, non-empty strings that contain neither ``=`` nor a NUL
    character.

    Raises:
        ValueError: if the value does not satisfy the contract.
    """
    if install_only_env is None:
        return None

    if not isinstance(install_only_env, tuple) or not install_only_env:
        msg = (
            "install_only_env must be a non-empty tuple of distinct, non-empty "
            "environment variable names; got "
            f"{install_only_env!r}"
        )
        raise ValueError(msg)

    names: list[str] = []
    seen: set[str] = set()
    for name in install_only_env:
        if not isinstance(name, str) or not name:
            msg = (
                f"Every install_only_env entry must be a non-empty string; got {name!r}"
            )
            raise ValueError(msg)
        if "=" in name or "\x00" in name:
            msg = (
                "install_only_env entry names must not contain '=' or NUL "
                f"characters; got {name!r}"
            )
            raise ValueError(msg)
        if name in seen:
            msg = (
                "install_only_env entry names must be distinct; "
                f"{name!r} appears more than once"
            )
            raise ValueError(msg)
        seen.add(name)
        names.append(name)

    return tuple(names)


class InstallEnvPermit:
    """An opaque, one-time permit for delivering install-only environment values.

    Permits are issued by :meth:`nox.sessions.Session.install_env` and passed
    back to :meth:`nox.sessions.Session.install` or
    :meth:`nox.sessions.Session.run_install` through ``install_env=``.

    A permit may be used to start at most one subprocess. While that
    subprocess is running (and after it has started, regardless of its exit
    code), reusing the permit raises :class:`ValueError`. If the program
    cannot be found or launching fails before the process is created, the
    permit remains reusable.
    """

    __slots__ = ("_guard", "_id", "_lock", "_state")

    _STATE_ISSUED = "issued"
    _STATE_ACTIVE = "active"
    _STATE_USED = "used"

    def __init__(self, guard: InstallOnlyEnvGuard, permit_id: int) -> None:
        self._guard = guard
        self._id = permit_id
        self._lock = threading.Lock()
        self._state = self._STATE_ISSUED

    def __repr__(self) -> str:
        return f"<InstallEnvPermit {self._id} state={self._state}>"

    def authorize(self, env: Mapping[str, str | None] | None) -> dict[str, str]:
        """Claim the permit for an imminent launch and compute its environment.

        This is called by the subprocess launch layer immediately before
        creating the child process. It atomically transitions the permit from
        ``issued`` to ``active`` and returns the environment that the child
        should receive.

        Raises:
            ValueError: if the issuing session has ended, the permit is already
                in use by a running launch, or it has already been consumed.
        """
        with self._lock:
            if not self._guard.is_active():
                msg = (
                    "This install_env permit was issued by a session execution "
                    "that has already ended."
                )
                raise ValueError(msg)
            if self._state == self._STATE_ACTIVE:
                msg = (
                    "This install_env permit is already being used by another "
                    "concurrent command."
                )
                raise ValueError(msg)
            if self._state == self._STATE_USED:
                msg = "This install_env permit has already been used."
                raise ValueError(msg)
            self._state = self._STATE_ACTIVE
            return self._guard.deliver_env(env)

    def launch_started(self) -> None:
        """Mark the permit consumed because the child process was created."""
        with self._lock:
            # The process has started; the permit is spent even if the command
            # later exits non-zero or communication fails.
            self._state = self._STATE_USED

    def launch_failed(self) -> None:
        """Return the permit to the issued state after a failed launch attempt.

        Called when ``subprocess.Popen`` raises before a child process exists.
        """
        with self._lock:
            if self._state == self._STATE_ACTIVE:
                self._state = self._STATE_ISSUED


class InstallOnlyEnvGuard:
    """Holds the per-execution install-only environment state.

    One guard is created for each execution of an enabled session, before the
    virtual environment is created or checked. It owns the captured snapshot,
    the active flag and all permits issued during that execution.
    """

    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names
        # Snapshot only the values that actually exist in the outer
        # environment at capture time. Missing names stay missing forever.
        self._values: dict[str, str] = {
            name: os.environ[name] for name in names if name in os.environ
        }
        self._active = True
        self._lock = threading.Lock()
        self._next_permit_id = 0
        self._permits: set[InstallEnvPermit] = set()

    def is_active(self) -> bool:
        """Return whether the owning session execution is still running."""
        return self._active

    def captured_values(self) -> dict[str, str]:
        """Return a copy of the captured name/value snapshot."""
        return dict(self._values)

    def issue_permit(self) -> InstallEnvPermit:
        """Issue a new one-time permit, if the session is still executing."""
        with self._lock:
            if not self._active:
                msg = (
                    "session.install_env() can only be called while the "
                    "install_only_env session is executing."
                )
                raise ValueError(msg)
            self._next_permit_id += 1
            permit = InstallEnvPermit(self, self._next_permit_id)
            self._permits.add(permit)
            return permit

    def close(self) -> None:
        """Mark the execution finished; outstanding permits become invalid."""
        with self._lock:
            self._active = False

    def owns_permit(self, permit: Any) -> bool:
        """Return True if ``permit`` is a genuine permit of this execution."""
        return isinstance(permit, InstallEnvPermit) and permit._guard is self

    def strip_env(self, env: Mapping[str, Any] | None) -> dict[str, Any]:
        """Return a copy of ``env`` with every guarded name removed.

        ``env=None`` means the caller would otherwise inherit
        ``os.environ``; in that case a filtered copy of the outer environment
        is returned instead. The original mapping and ``os.environ`` are never
        modified.
        """
        if env is None:
            return {
                key: value for key, value in os.environ.items() if key not in self.names
            }
        return {key: value for key, value in env.items() if key not in self.names}

    def deliver_env(self, env: Mapping[str, str | None] | None) -> dict[str, str]:
        """Build the environment for a permitted launch.

        All guarded names are first removed from the merged environment so
        that values from the outer environment, ``session.env`` or the call's
        ``env`` mapping cannot override the snapshot. The captured values are
        then added back, but only for names that existed at capture time.
        """
        delivered: dict[str, str] = {}
        if env is not None:
            for key, value in env.items():
                if key in self.names or value is None:
                    continue
                delivered[key] = value
        delivered.update(self._values)
        return delivered


# Stack of guards for session executions currently active on this thread.
# It is consulted by the subprocess launch layer for commands (such as
# virtualenv creation) that do not go through Session._run and therefore do
# not carry the guard explicitly. Nox runs sessions sequentially, so the
# stack normally holds at most one guard; a stack keeps nested/test usage
# well-defined.
_ACTIVE_GUARDS: list[InstallOnlyEnvGuard] = []


@contextlib.contextmanager
def install_only_env_scope(
    guard: InstallOnlyEnvGuard | None,
) -> Iterator[None]:
    """Activate ``guard`` for the duration of one session execution."""
    if guard is None:
        yield
        return

    _ACTIVE_GUARDS.append(guard)
    try:
        yield
    finally:
        _ACTIVE_GUARDS.pop()
        guard.close()


def get_active_guard() -> InstallOnlyEnvGuard | None:
    """Return the guard active for the current session execution, if any."""
    return _ACTIVE_GUARDS[-1] if _ACTIVE_GUARDS else None


def prepare_install_only_guard(
    global_config: Any, func: Any
) -> InstallOnlyEnvGuard | None:
    """Validate the platform/backend support and build the execution guard.

    Returns ``None`` when the session did not opt into ``install_only_env``.

    The effective backend is resolved with the same precedence and fallback
    rules as :func:`nox.virtualenv.get_virtualenv`.

    Raises:
        ValueError: if the option is enabled but the platform is not Linux or
            the effective backend is not ``virtualenv``.
    """
    names = getattr(func, "install_only_env", None)
    if names is None:
        return None

    # In production ``func`` is a validated ``Func``/``Call`` whose value is
    # a normalized tuple or None. Lightweight test doubles (for example a
    # bare ``mock.Mock``) may expose an auto-generated attribute here; only a
    # real tuple opts the session into the feature.
    if not isinstance(names, tuple):
        return None

    # Re-validate the entries so direct construction paths are covered too.
    names = validate_install_only_env(names)
    assert names is not None

    import sys

    if not sys.platform.startswith("linux"):
        msg = (
            "install_only_env is only supported on Linux with the 'virtualenv' "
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
            "install_only_env is only supported with the 'virtualenv' backend "
            f"on Linux, but the resolved virtualenv backend is {backend!r}."
        )
        raise ValueError(msg)

    return InstallOnlyEnvGuard(names)
