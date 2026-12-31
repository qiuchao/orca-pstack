# Project opt-in and model routing

## Enable one project

Create `.pstack/project.json` at the project root with this JSON object.

```json
{"enabled": true}
```

Use `project_root(directory)` to find the active root. Inside Git, the nearest
`.git` directory or file defines the root. Each nested repository, submodule and
linked worktree needs its own opt-in. Outside Git, pass the exact standalone
directory. Keep both project files directly under its own `.pstack` directory.
The resolver rejects links that redirect these files.

A missing marker, missing `enabled` key or `false` returns `None` before model
configuration is read. Malformed JSON, duplicate keys and non-boolean flags
raise `ValueError`. Pass the returned root to `routes`. It checks opt-in again
on every call, including after a project switch.

## Choose models

The release supplies [config/models.json](../config/models.json). An enabled
project can override individual settings in `.pstack/models.json`. The example
below changes the effort of the `codex` alias throughout the project, gives bug
fixes a different effort and limits the second reviewer's backups to one.

```json
{
  "aliases": {"codex": {"effort": "medium"}},
  "roles": {
    "bug-fix": {"primary": {"effort": "xhigh"}},
    "interrogate reviewers": {
      "seats": {"1": {"fallbacks": ["gemini"]}}
    }
  }
}
```

Each alias defines four strings. Use the Orca agent ID, the provider's native
model ID, its reasoning effort and a consistent vendor ID across agents.

```json
{"agent": "codex", "model": "gpt-5.5", "effort": "high", "vendor": "openai"}
```

Choose IDs available to your installation with `orca agent installed --json`
and `orca agent models --agent codex --json`. Check each provider's supported
efforts before dispatch. Keep credentials in the provider's authentication
store. Review project overrides before running agents, including the declared
vendor for any custom model.

## Role and seat inheritance

Use the nine exact [pstack role names](https://github.com/cursor/plugins/blob/main/pstack/skills/setup-pstack/SKILL.md)
exported by `orca_pstack.policy.ROLES`.

- `feature, refactoring` is one role. It and `bug-fix`, `perf-issue`, `hillclimb`,
  `judgment and prose` and `swarm workers` each have a single seat (index 0).
- `arena runners`, `arena cross-judge pool` and `interrogate reviewers` each have a
  `seats` object. Use consecutive keys `"0"`, `"1"` and so on in the merged policy.
  A project can override just one key. For the judge pool, try seats in order
  and stop after selecting one eligible judge from a different vendor.

Each seat has a `primary` and an optional ordered `fallbacks` list. Each entry can
name an alias or supply a full model object. Project alias changes apply before
resolving any role. A partial `primary` object overrides individual fields of the
inherited primary. A new alias reference replaces the primary. Omitted fields
inherit their values. A supplied list replaces the entire list, and `[]` clears it.

## Select a candidate

```python
from orca_pstack.policy import project_root, routes

root = project_root(directory)
if root is not None:
    candidates = routes(release, root, "arena cross-judge pool", seat=0,
                        excluded=(author_vendor,))
```

Use `pathlib.Path` values for `directory` and the release root. The result is an
ordered list of four-field dictionaries. Pass the author's vendor and any
already selected vendors in `excluded` to require independent choices. Entries
match vendor, agent or model IDs case-insensitively. The caller checks live
availability in order and records the vendor actually selected for each seat.

Unknown fields, aliases, roles or seats, duplicate agent/model pairs within a
seat or among a panel's primaries, and an exhausted seat raise `ValueError`.
If the provider checks exhaust the returned list, report that seat as unavailable.
