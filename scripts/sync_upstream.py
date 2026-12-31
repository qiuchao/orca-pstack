"""Refresh the vendored pstack tree at an explicit cursor/plugins commit."""

import argparse
import io
import json
import ntpath
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path, PureWindowsPath
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orca_pstack.releases import LOCK, UPSTREAM, _mode, _write, upstream_lock, verify_upstream


def _safe_part(part: str) -> bool:
    if not part or part.endswith((".", " ")) or part.casefold() == ".git":
        return False
    if hasattr(ntpath, "isreserved"):
        return not ntpath.isreserved(part)
    return not PureWindowsPath(part).is_reserved()


def _archive(archive: zipfile.ZipFile, commit: str) -> tuple[dict[str, bytes], dict]:
    if archive.comment != commit.encode():
        raise ValueError("GitHub archive does not identify the requested commit")
    prefix = f"plugins-{commit}/pstack/"
    files = {}
    executables = []
    seen = set()
    for member in archive.infolist():
        if not member.orig_filename.startswith(prefix) or member.is_dir():
            continue
        name = member.orig_filename[len(prefix):]
        mode = member.external_attr >> 16
        if (
            mode not in (0, 0o100644, 0o100755)
            or name.casefold() in seen
            or "\\" in name or ":" in name or "\0" in name
            or not all(map(_safe_part, name.split("/")))
        ):
            raise ValueError(f"Unexpected or unsafe archive entry: {name}")
        seen.add(name.casefold())
        files[name] = archive.read(member)
        if mode == 0o100755:
            executables.append(name)
    return files, upstream_lock(files, commit, sorted(executables))


def fetch(commit: str) -> tuple[dict[str, bytes], dict]:
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("Specify the full 40-character lowercase Git commit SHA")
    url = f"https://codeload.github.com/cursor/plugins/zip/{commit}"
    with urlopen(url, timeout=60) as response:
        data = response.read()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return _archive(archive, commit)


def publish(root: Path, files: dict[str, bytes], lock: dict) -> None:
    stage = root / ".harness/tmp/pstack-sync"
    stage.mkdir(parents=True)  # Exclusive across syncs. An interrupted sync keeps its backup here.
    backup = stage / "previous"
    target = root / UPSTREAM
    try:
        if os.path.lexists(target.parent):
            _mode(target.parent)
        if os.path.lexists(target) or os.path.lexists(root / LOCK):
            existing = verify_upstream(root)
            if existing == lock:
                return
        _write(stage / UPSTREAM, files, lock["executables"])
        (stage / LOCK).write_bytes((json.dumps(lock, indent=2) + "\n").encode())
        verify_upstream(stage)
        target.parent.mkdir(exist_ok=True)
        if target.exists():
            target.rename(backup)
        try:
            (stage / UPSTREAM).rename(target)
            try:
                os.replace(stage / LOCK, root / LOCK)
            except BaseException:
                target.rename(stage / UPSTREAM)
                raise
        except BaseException:
            if backup.exists():
                backup.rename(target)
            raise
        if backup.exists():
            shutil.rmtree(backup)
    finally:
        if not backup.exists():
            shutil.rmtree(stage)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--commit", help="sync this full upstream commit SHA")
    action.add_argument("--check", action="store_true", help="verify the local tree offline")
    args = parser.parse_args()
    try:
        if args.check:
            lock = verify_upstream(ROOT)
        else:
            files, lock = fetch(args.commit)
            publish(ROOT, files, lock)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        parser.exit(1, f"sync_upstream: {error}\n")
    print(f"pstack {lock['version']} commit={lock['commit']} tree={lock['tree']} sha256={lock['sha256']}")


if __name__ == "__main__":
    main()
