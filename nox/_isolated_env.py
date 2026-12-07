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

"""Support for the ``--isolated-envdirs`` command-line option.

By default Nox derives a session's virtualenv directory from its friendly
name, folding spaces, dashes and other characters into a single normalized
form. Two distinct sessions (for example ``cheese list`` and
``cheese-list``) can therefore end up sharing one directory, and the second
session may silently reuse -- and with ``-R`` skip installing into -- an
environment that was created for the first one.

When ``--isolated-envdirs`` is enabled, every session gets a dedicated
directory inside ``--envdir`` whose name is derived from the *ownership* of
the environment: the Noxfile's symlink-resolved absolute path and the
session's fully expanded signature. The mapping is deterministic, so the
same session always lands on the same directory no matter how it was
selected on the command line, while different sessions never share one.

Each isolated directory is paired with a small ownership record and a lock
file (both kept in a metadata subdirectory of ``--envdir``). The record lets
Nox refuse to touch directories whose ownership cannot be verified -- such
as directories left behind by older Nox versions -- and the lock serializes
concurrent Nox processes that target the same environment. The lock is held
by the Nox process only and is released automatically by the kernel if the
process exits, so a crashed run never blocks later runs.

This feature is only supported on Linux with the ``virtualenv`` backend.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import unicodedata
from typing import TYPE_CHECKING, Any

from nox.logger import logger

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "IsolatedEnvdir",
    "IsolatedEnvdirsError",
    "compute_isolated_envdir",
    "isolated_envdir_name",
    "isolated_envdirs_scope",
    "prepare_isolated_envdir",
    "validate_isolated_envdirs",
]


def __dir__() -> list[str]:
    return __all__


# Use for test mocking and to make mypy happy
_PLATFORM = sys.platform

#: Version of the ownership record format.
_MARKER_VERSION = 1

#: Name of the metadata subdirectory inside ``--envdir`` that holds the
#: ownership records and lock files. The leading dot guarantees the name can
#: never collide with a legacy environment directory, because the legacy
#: name normalization replaces dots with dashes.
_METADATA_DIRNAME = ".isolated-envdirs"


class IsolatedEnvdirsError(Exception):
    """Raised when an isolated environment directory cannot be used safely."""


def _slugify(signature: str) -> str:
    """Return a human-readable name fragment for a session signature.

    This intentionally applies the same lossy normalization as the legacy
    directory layout; uniqueness is provided by the digest appended to the
    slug, the slug only keeps directory names recognizable.
    """
    slug = unicodedata.normalize("NFKD", signature).encode("ascii", "ignore")
    normalized = slug.decode("ascii")
    normalized = re.sub(r"[^\w\s-]", "-", normalized).strip().lower()
    normalized = re.sub(r"[-\s]+", "-", normalized)
    return normalized.strip("-")


def isolated_envdir_name(noxfile: str, signature: str) -> str:
    """Return the deterministic directory name for an ownership pair.

    Args:
        noxfile: The Noxfile's symlink-resolved absolute path.
        signature: The session's fully expanded signature (its friendly
            name, e.g. ``tests-3.12(django='2.0')``).
    """
    digest = hashlib.sha256(f"{noxfile}\0{signature}".encode()).hexdigest()[:16]
    slug = _slugify(signature)[:32].strip("-")
    return f"{slug or 'session'}-{digest}"


def compute_isolated_envdir(envdir: str, noxfile: str, signature: str) -> str:
    """Return the isolated environment directory for a session.

    The result only depends on the symlink-resolved Noxfile path and the
    expanded session signature, so it is stable across Nox restarts and
    environment rebuilds, and independent of how the session was selected.
    """
    resolved_noxfile = os.path.realpath(noxfile)
    return os.path.join(envdir, isolated_envdir_name(resolved_noxfile, signature))


def validate_isolated_envdirs(global_config: Any, func: Any) -> None:
    """Validate that this session may use ``--isolated-envdirs``.

    The effective backend is resolved with the same precedence and fallback
    rules as :func:`nox.virtualenv.get_virtualenv`.

    Raises:
        IsolatedEnvdirsError: if the platform is not Linux or the resolved
            backend is not ``virtualenv``.
        ValueError: if the configured backend chain is invalid.
    """
    if not _PLATFORM.startswith("linux"):
        msg = (
            "--isolated-envdirs is only supported on Linux with the "
            f"'virtualenv' backend, but the current platform is {_PLATFORM!r}."
        )
        raise IsolatedEnvdirsError(msg)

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
            "--isolated-envdirs is only supported with the 'virtualenv' "
            f"backend on Linux, but the resolved virtualenv backend is {backend!r}."
        )
        raise IsolatedEnvdirsError(msg)


class IsolatedEnvdir:
    """Lock and ownership bookkeeping for one isolated environment directory.

    One instance exists per session execution. :meth:`acquire` takes the
    directory's lock (blocking until any other Nox process holding it
    finishes its session) and verifies or establishes the ownership record;
    :meth:`release` frees the lock. The environment directory itself is
    created later by the regular virtualenv creation logic.
    """

    def __init__(self, envdir: str, noxfile: str, signature: str) -> None:
        # Absolutize the root so that lock and ownership operations do not
        # depend on the process working directory.
        self.envdir = os.path.abspath(envdir)
        self.noxfile = os.path.realpath(noxfile)
        self.signature = signature
        self.dirname = isolated_envdir_name(self.noxfile, signature)
        self.path = os.path.join(self.envdir, self.dirname)
        self._lock_fd: int | None = None

    @property
    def _metadata_dir(self) -> str:
        return os.path.join(self.envdir, _METADATA_DIRNAME)

    @property
    def _lock_path(self) -> str:
        return os.path.join(self._metadata_dir, f"{self.dirname}.lock")

    @property
    def _marker_path(self) -> str:
        return os.path.join(self._metadata_dir, f"{self.dirname}.json")

    def _ownership_record(self) -> dict[str, Any]:
        return {
            "version": _MARKER_VERSION,
            "noxfile": self.noxfile,
            "session": self.signature,
        }

    def _write_ownership_record(self) -> None:
        """Atomically write the ownership record, or fail trying."""
        tmp_path = f"{self._marker_path}.{os.getpid()}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as record_file:
                json.dump(self._ownership_record(), record_file)
            os.replace(tmp_path, self._marker_path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
            msg = (
                "Cannot record the ownership of isolated environment directory"
                f" {self.path!r}: {exc}"
            )
            raise IsolatedEnvdirsError(msg) from exc

    def _check_ownership(self) -> None:
        """Verify an existing environment directory belongs to this session.

        Directories whose ownership cannot be reliably established -- a
        missing or unreadable record, or a record naming a different Noxfile
        or session -- are left untouched and reported as errors.
        """
        try:
            with open(self._marker_path, encoding="utf-8") as record_file:
                record = json.load(record_file)
        except FileNotFoundError as exc:
            msg = (
                f"Refusing to use {self.path!r}: it has no Nox ownership"
                " record, so it may belong to an older Nox version or to"
                " another tool. Remove it manually if it is safe to do so."
            )
            raise IsolatedEnvdirsError(msg) from exc
        except (OSError, ValueError) as exc:
            msg = (
                f"Cannot read the ownership record of isolated environment"
                f" directory {self.path!r}: {exc}"
            )
            raise IsolatedEnvdirsError(msg) from exc

        expected = self._ownership_record()
        if (
            not isinstance(record, dict)
            or record.get("version") != expected["version"]
            or record.get("noxfile") != expected["noxfile"]
            or record.get("session") != expected["session"]
        ):
            msg = (
                f"Refusing to use {self.path!r}: its ownership record does not"
                f" match session {self.signature!r} from Noxfile"
                f" {self.noxfile!r}."
            )
            raise IsolatedEnvdirsError(msg)

    def _establish_ownership(self) -> None:
        """Check or create the ownership record for the environment."""
        if os.path.exists(self.path):
            self._check_ownership()
        else:
            # The directory does not exist yet; any stale record is orphaned
            # and can be replaced. Writing the record now also proves the
            # metadata directory is usable before any environment is built.
            self._write_ownership_record()

    def acquire(self) -> None:
        """Take the directory lock and establish ownership.

        Blocks until any other Nox process currently working on this
        environment has finished its session. The lock is an advisory
        ``flock`` on a dedicated lock file, so it is released automatically
        if the holding process (and any commands it launched) exits.

        Raises:
            IsolatedEnvdirsError: if the lock or ownership cannot be
                established reliably.
        """
        if self._lock_fd is not None:
            msg = f"Isolated environment {self.path!r} is already locked."
            raise IsolatedEnvdirsError(msg)

        # Imported lazily: fcntl does not exist on Windows, but sessions are
        # validated to run on Linux before a lock is ever attempted.
        import fcntl

        try:
            os.makedirs(self._metadata_dir, exist_ok=True)
            # O_CLOEXEC (the default for os.open) keeps the lock out of the
            # commands Nox launches, so the lock is held by this process only.
            lock_fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o666)
        except OSError as exc:
            msg = (
                "Cannot set up the lock for isolated environment directory"
                f" {self.path!r}: {exc}"
            )
            raise IsolatedEnvdirsError(msg) from exc

        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.info(
                    f"Waiting for another Nox process to finish using {self.path} ..."
                )
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError as exc:
            os.close(lock_fd)
            msg = f"Cannot lock isolated environment directory {self.path!r}: {exc}"
            raise IsolatedEnvdirsError(msg) from exc

        self._lock_fd = lock_fd
        try:
            self._establish_ownership()
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        """Release the directory lock."""
        lock_fd, self._lock_fd = self._lock_fd, None
        if lock_fd is None:
            return
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    def __enter__(self) -> IsolatedEnvdir:  # noqa: PYI034
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


@contextlib.contextmanager
def isolated_envdirs_scope(isolated: IsolatedEnvdir | None) -> Iterator[None]:
    """Hold ``isolated``'s lock for the duration of one session execution."""
    if isolated is None:
        yield
        return

    isolated.acquire()
    try:
        yield
    finally:
        isolated.release()


def prepare_isolated_envdir(
    global_config: Any, func: Any, signature: str
) -> IsolatedEnvdir | None:
    """Validate support and build the isolation guard for one session.

    Returns ``None`` when ``--isolated-envdirs`` is not enabled, in which
    case directory layout and environment reuse behave exactly as before.

    Raises:
        IsolatedEnvdirsError: if the option is enabled but this session is
            not supported (non-Linux platform or non-``virtualenv`` backend).
    """
    if not getattr(global_config, "isolated_envdirs", False):
        return None

    validate_isolated_envdirs(global_config, func)
    return IsolatedEnvdir(
        envdir=os.fspath(global_config.envdir),
        noxfile=global_config.noxfile,
        signature=signature,
    )
