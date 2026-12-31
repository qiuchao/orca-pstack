# Pinned pstack releases

Use Python 3.10 or newer from the repository root. The release tools use the standard library. Installation, verification and rollback work offline from a trusted copy of this repository. Only the maintainer sync command downloads files.

## Install, update and roll back

The Python API accepts a source root and an installation home. Use a private local directory for each host, such as `~/.orca-pstack`. Keep the source stable while installing. The example installs the current checkout and selects a release once for a task.

```python
from pathlib import Path
from orca_pstack.releases import current, install, rollback, verify

home = Path.home() / ".orca-pstack"
source = Path.cwd()
verify(source)
install(source, home)
root = current(home)
worker = root / "upstream/pstack/skills/poteto-mode/worker.md"
```

- To update, run `install(source, home)` from the new checkout. It returns the installed root. Reinstalling the active version keeps its rollback history.
- To revert one change, call `rollback(home)`. It verifies the previous release before selecting it and returns that root. Another rollback steps back again.
- Pass the pinned `root` to every step and worker of the task, including resumed work. Read the package, configuration, adapter and prompts from this root throughout the task. Call `verify(root)` to recheck it. Select `current(home)` again for the next task.

Each `versions/<id>/` contains `upstream/pstack/`, `upstream.lock.json`, `orca_pstack/`, `config/`, `adapters/orca/` and the repository license when present. Every regular file in these components contributes its relative path and exact contents to the SHA-256 ID, except Python package caches. Use a clean checkout and keep personal configuration elsewhere. Even an adapter-only change creates a new release. Version directories remain available for pinned tasks after updates and rollbacks.

The preflight checks the upstream lock, both plugin manifests, the MIT license, agent names, the Poteto skill and worker, and the Feature and Bug fix playbook headings. It requires the Python entry points and runtime modules, `config/models.json`, and both Orca adapter guides before activation. It compiles the Python sources in memory and parses JSON under `config/`. These checks cover file integrity and structure. Review workflow behavior when upgrading. Trust the source of the lock and integration code as you would any downloaded executable.

Use the updated CLI checkout for existing installations. For snapshots that
predate preview binding, the CLI applies its checked dispatch and recovery
functions to the original workflow, brief and saved route list.

Installation stages and verifies a copy before publishing its directory. An OS file lock serializes the history change. A single atomic replacement updates `state.json` with the active ID last. After a process interruption, retry the install. A completed but unselected version can be reused. Partial `.install-*` and `.state-*` directories stay outside the history. Use a local filesystem with file locking and atomic renames. Keep Windows and WSL installations in their respective home directories.

Invalid metadata, altered installed content and an empty rollback history raise `ValueError`. Missing files or an absent installation raise `FileNotFoundError`. Other filesystem errors propagate as `OSError`. If a version fails verification, roll back to a verified version or install into a fresh home from a trusted source.

## Refresh the official source

Choose a full 40-character lowercase commit ID from [cursor/plugins history](https://github.com/cursor/plugins/commits/main/pstack/). For example, to reproduce the pstack 0.15.51 snapshot, run these commands in a clean checkout.

```sh
python -B scripts/sync_upstream.py --commit aa9d1dfec8a1e0a24e6cd71fb4f85d8ce66e75cb
python -B scripts/sync_upstream.py --check
python -B -m unittest discover -s tests
git diff -- upstream.lock.json upstream/pstack
```

The sync reads GitHub's commit archive over HTTPS, verifies its commit marker and writes only the `pstack/` subtree. It keeps the upstream MIT license and original bytes. The lock records the commit, plugin version, Git tree ID, executable paths and a SHA-256 digest binding the metadata to the files. The offline `--check` recomputes the tree and digest. A changed checkout blocks sync to protect local edits. Keep host-specific changes in the adapter layer.

Compare `tree` with the official `pstack` tree for the chosen commit. After staging the reviewed subtree and lock, compare `git write-tree --prefix=upstream/pstack/` with `tree` as well. Git preserves the subtree's bytes through `.gitattributes`. On filesystems that ignore execute bits, use `git update-index --chmod=+x -- upstream/pstack/<path>` for new executable paths listed in the lock and `--chmod=-x` for paths that lost the bit. Installation restores the locked executable bits on POSIX.

Only one sync can publish at a time. A failed lock write restores the previous source. If a hard interruption leaves `.pstack-sync/`, confirm the sync stopped and preserve that directory before recovery. It may contain the old subtree under `previous/`. Run `--check` against the checkout. If it fails, recover the subtree and matching lock together from a trusted revision, then rerun the check before retrying the sync.
