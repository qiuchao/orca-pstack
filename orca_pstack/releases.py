"""Verify the pinned pstack source and manage offline Orca releases."""

import hashlib
import json
import re
import stat
from pathlib import Path


UPSTREAM = "upstream/pstack"
LOCK = "upstream.lock.json"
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


def _files(directory: Path) -> dict[str, bytes]:
    if not stat.S_ISDIR(_mode(directory)):
        raise ValueError(f"Expected a directory: {directory}")
    files = {}
    for path in directory.iterdir():
        if stat.S_ISDIR(_mode(path)):
            for name, data in _files(path).items():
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
    if not license_text.startswith(b"MIT License\n") or b"Permission is hereby granted" not in license_text:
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
