"""Verify the pinned pstack source and manage offline Orca releases."""

import errno
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple


UPSTREAM = "upstream/pstack"
LOCK = "upstream.lock.json"
_LOCK_TIMEOUT = 180
_REQUIRED = {
    "agents/poteto-agent.md": "name: poteto-agent",
    "agents/comment-sicko.md": "name: comment-sicko",
    "skills/poteto-mode/SKILL.md": "name: poteto-mode",
    "skills/poteto-mode/worker.md": "",
    "skills/poteto-mode/playbooks/feature.md": "### Feature",
    "skills/poteto-mode/playbooks/bug-fix.md": "### Bug fix",
}


def _mode(path: Path) -> int:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    if stat.S_ISLNK(info.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Links and junctions are not supported: {path}")
    return info.st_mode


def _read(path: Path) -> bytes:
    if not stat.S_ISREG(_mode(path)):
        raise ValueError(f"Expected a regular file: {path}")
    return path.read_bytes()


def _files(directory: Path, *, package: bool = False) -> dict[str, bytes]:
    if not stat.S_ISDIR(_mode(directory)):
        raise ValueError(f"Expected a directory: {directory}")
    files = {}
    for path in directory.iterdir():
        if package and (path.name == "__pycache__" or path.suffix == ".pyc"):
            continue
        if stat.S_ISDIR(_mode(path)):
            for name, data in _files(path, package=package).items():
                files[f"{path.name}/{name}"] = data
        else:
            files[path.name] = _read(path)
    return files


def _json(data: bytes, name: str) -> dict:
    obj = json.loads(data.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError(f"Expected a JSON object: {name}")
    return obj


def _digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def _git_object(kind: str, data: bytes) -> bytes:
    header = f"{kind} {len(data)}\0".encode()
    return hashlib.sha1(header + data, usedforsecurity=False).digest()


def _git_tree(files: dict[str, bytes], executables: list[str]) -> str:
    # Git sorts a directory as if its name ended with '/', but stores the bare name.
    trees = {}
    for path, data in files.items():
        parent, _, name = path.rpartition("/")
        mode = b"100755" if path in executables else b"100644"
        trees.setdefault(parent, {})[name] = (mode, _git_object("blob", data))
        while parent:
            parent = parent.rpartition("/")[0]
            trees.setdefault(parent, {})
    for path in sorted(trees, reverse=True):
        data = b"".join(
            mode + b" " + name.rstrip("/").encode() + b"\0" + oid
            for name, (mode, oid) in sorted(trees[path].items())
        )
        oid = _git_object("tree", data)
        if not path:
            return oid.hex()
        parent, _, name = path.rpartition("/")
        trees[parent][name + "/"] = (b"40000", oid)
    raise ValueError("Empty upstream source")


def upstream_lock(files: dict[str, bytes], commit: str, executables: list[str]) -> dict:
    """Check the upstream layout and bind the source identity and modes to its bytes."""
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("Expected a full Git commit ID")
    if (
        not isinstance(executables, list)
        or not all(isinstance(p, str) and p in files for p in executables)
        or executables != sorted(set(executables))
    ):
        raise ValueError("Invalid upstream executable list")
    for name, marker in _REQUIRED.items():
        content = files.get(name, b"").decode("utf-8").strip()
        if not content or (marker and marker not in content.splitlines()):
            raise ValueError(f"Missing or incompatible upstream entry: {name}")
    license_text = files.get("LICENSE", b"")
    if (
        not license_text.startswith(b"MIT License\n")
        or b"Permission is hereby granted" not in license_text
    ):
        raise ValueError("Expected pstack's MIT license")
    version = None
    for name in ("plugin.json", ".cursor-plugin/plugin.json"):
        plugin = _json(files.get(name, b"{}"), name)
        if plugin.get("name") != "pstack" or plugin.get("license") != "MIT":
            raise ValueError(f"Unexpected plugin identity or license: {name}")
        if version is None:
            version = plugin.get("version")
        if not isinstance(version, str) or not version.strip() or plugin.get("version") != version:
            raise ValueError("Missing or inconsistent pstack version")

    metadata = {
        "schema": 1,
        "repository": "https://github.com/cursor/plugins",
        "path": "pstack",
        "commit": commit,
        "tree": _git_tree(files, executables),
        "version": version,
        "executables": executables,
    }
    identity = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
    return {**metadata, "sha256": _digest({**files, "": identity})}


def _upstream(source: Path) -> tuple[dict[str, bytes], dict]:
    _mode(source / "upstream")
    files = _files(source / UPSTREAM)
    raw = _read(source / LOCK)
    lock = _json(raw, LOCK)
    expected = upstream_lock(files, lock.get("commit"), lock.get("executables"))
    if type(lock.get("schema")) is not int or lock != expected:
        raise ValueError(f"Upstream files or metadata do not match {LOCK}")
    return {LOCK: raw, **{f"{UPSTREAM}/{name}": data for name, data in files.items()}}, lock


def verify_upstream(source: Path) -> dict:
    """Return the verified lock, without network access or a Git checkout."""
    return _upstream(source)[1]


def _write(directory: Path, files: dict[str, bytes], executables: list[str]) -> None:
    for name, data in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
        if name in executables:
            path.chmod(0o755)


_COMPONENTS = ("orca_pstack", "config", "adapters/orca")
_RUNTIME_FILES = (
    "orca_pstack/__init__.py", "orca_pstack/__main__.py", "orca_pstack/releases.py",
    "orca_pstack/runtime.py", "orca_pstack/policy.py", "orca_pstack/dispatch.py",
    "orca_pstack/_dispatch_cli.py", "orca_pstack/lifecycle.py", "config/models.json",
    "adapters/orca/runtime.md", "adapters/orca/bot.md",
)
_VERSION = re.compile("[0-9a-f]{64}")


class _Release(NamedTuple):
    files: dict[str, bytes]
    executables: list[str]
    version: str


def _snapshot(source: Path) -> _Release:
    _mode(source)
    files, lock = _upstream(source)
    _mode(source / "adapters")
    for component in _COMPONENTS:
        contents = _files(source / component, package=component == "orca_pstack")
        if not contents:
            raise ValueError(f"Empty release component: {component}")
        for name, data in contents.items():
            path = f"{component}/{name}"
            if component == "orca_pstack" and name.endswith(".py"):
                try:
                    compile(data, path, "exec", dont_inherit=True)
                except SyntaxError as error:
                    raise ValueError(f"Invalid Python in {path}: {error}") from error
            if component == "config" and name.endswith(".json"):
                json.loads(data.decode("utf-8"))
            files[path] = data
    installed_version = source.parent.name == "versions" and _VERSION.fullmatch(source.name)
    for path in _RUNTIME_FILES:
        # Already installed snapshots are bound to their original module list by the digest.
        if installed_version and path == "orca_pstack/lifecycle.py":
            continue
        if path not in files:
            raise ValueError(f"Missing release file: {path}")
    if os.path.lexists(source / "LICENSE"):
        files["LICENSE"] = _read(source / "LICENSE")
    version = _digest(files)
    if installed_version and source.name != version:
        raise ValueError(f"Installed release content does not match its ID: {source}")
    return _Release(files, [f"{UPSTREAM}/{name}" for name in lock["executables"]], version)


def verify(source: Path) -> None:
    """Check release compatibility and verify the identity of an installed version."""
    _snapshot(Path(os.path.abspath(source)))


class LockTimeout(TimeoutError):
    """Another writer held the file lock through the acquisition deadline."""


def _acquire(stream):
    # LK_LOCK gives up after ten attempts. A native removal alone can take 90s.
    deadline = time.monotonic() + _LOCK_TIMEOUT
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            # The CRT maps a byte-range lock conflict to EACCES. If a native
            # error is available, only ERROR_LOCK_VIOLATION indicates contention.
            winerror = getattr(exc, "winerror", None)
            busy = winerror == 33 if winerror is not None else exc.errno in (errno.EACCES, errno.EAGAIN)
            if not busy:
                raise
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.1, remaining))
            if time.monotonic() >= deadline:
                raise LockTimeout(f"Timed out waiting for {stream.name}") from exc


@contextmanager
def _locked(home: Path, name=".release.lock"):
    # Keep the same inode across writers. The OS releases the lock on process exit.
    _mode(home)
    path = home / name
    if os.path.lexists(path):
        _mode(path)
    with path.open("a+b") as stream:
        stream.seek(0)
        _acquire(stream)
        yield


def _history(home: Path) -> list[str]:
    path = home / "state.json"
    if not os.path.lexists(path):
        return []
    history = _json(_read(path), path.name).get("history")
    if not isinstance(history, list) or not history or not all(
        isinstance(item, str) and _VERSION.fullmatch(item) for item in history
    ):
        raise ValueError(f"Invalid release history: {path}")
    return history


def _save(home: Path, history: list[str]) -> None:
    with tempfile.TemporaryDirectory(dir=home, prefix=".state-") as temp:
        path = Path(temp) / "state.json"
        with path.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump({"history": history}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(path, home / "state.json")


def install(source: Path, home: Path) -> Path:
    """Install or update from a trusted local checkout and return a stable release root."""
    source = Path(os.path.abspath(source))
    home = Path(os.path.abspath(home))
    if home == source or any(home.is_relative_to(source / part) for part in (*_COMPONENTS, UPSTREAM)):
        raise ValueError("Choose an installation home outside the release components")
    files, executables, version = _snapshot(source)
    home.mkdir(parents=True, exist_ok=True)
    _mode(home)
    versions = home / "versions"
    versions.mkdir(exist_ok=True)
    _mode(versions)
    target = versions / version
    with tempfile.TemporaryDirectory(dir=versions, prefix=".install-") as temp:
        staged = Path(temp) / "release"
        if not os.path.lexists(target):
            _write(staged, files, executables)
            if _snapshot(staged).version != version:
                raise ValueError("Incomplete release staging")
        with _locked(home):
            history = _history(home)
            if os.path.lexists(target):
                verify(target)
            else:
                staged.rename(target)
            if not history or history[-1] != version:
                _save(home, [*history, version])
    return target


def installed(home: Path, version: str) -> Path:
    """Verify a pinned release, even after the active version has changed."""
    if not _VERSION.fullmatch(version):
        raise ValueError("Expected a full installation ID")
    home = Path(os.path.abspath(home))
    _mode(home)
    _mode(home / "versions")
    target = home / "versions" / version
    verify(target)
    return target


def current(home: Path) -> Path:
    """Resolve and verify once at task start. Keep the returned root for the whole task."""
    home = Path(os.path.abspath(home))
    with _locked(home):
        history = _history(home)
    if not history:
        raise FileNotFoundError(f"No installed release in {home}")
    return installed(home, history[-1])


def rollback(home: Path) -> Path:
    """Return to the previous verified installation without removing any version."""
    home = Path(os.path.abspath(home))
    with _locked(home):
        history = _history(home)
        if len(history) < 2:
            raise ValueError("No earlier release available")
        target = installed(home, history[-2])
        _save(home, history[:-1])
        return target
