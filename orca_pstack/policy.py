"""Resolve opted-in project policy without loading a provider or starting an agent."""

import json
from pathlib import Path


ROLES = (
    "feature, refactoring",
    "bug-fix",
    "perf-issue",
    "hillclimb",
    "judgment and prose",
    "arena runners",
    "arena cross-judge pool",
    "swarm workers",
    "interrogate reviewers",
)
_PANELS = {"arena runners", "arena cross-judge pool", "interrogate reviewers"}
_FIELDS = ("agent", "model", "effort", "vendor")


def _object(value, where, allowed=None) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{where}: expected an object")
    if allowed is not None:
        for key in value:
            if key not in allowed:
                raise ValueError(f"{where}: unknown field {key!r}")
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _invalid_number(literal):
    raise ValueError(f"invalid JSON number {literal}")


def _read(path: Path, *, project_file=False) -> dict:
    try:
        if project_file and path.resolve() != path:
            raise ValueError("expected a file in this project's .pstack directory")
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_number)
        return _object(data, "top level")
    except FileNotFoundError as exc:
        if project_file:
            return {}
        raise ValueError(f"{path}: missing configuration") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _git_root(path: Path) -> Path | None:
    for directory in (path, *path.parents):
        # A worktree or submodule has a .git file, a normal checkout a directory.
        try:
            (directory / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"cannot check {directory} for .git: {exc}") from exc
        return directory
    return None


def project_root(path: Path) -> Path | None:
    """Return the nearest opted-in checkout, or the exact standalone directory."""
    path = path.resolve()
    if not path.is_dir():
        return None
    root = _git_root(path) or path
    marker = root / ".pstack" / "project.json"
    enabled = _read(marker, project_file=True).get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"{marker}: enabled must be a boolean")
    return root if enabled else None


def _token(value, where) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("-")
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        raise ValueError(f"{where}: expected a nonempty identifier")
    return value


def _candidate(value, where, aliases, base=None) -> dict:
    if isinstance(value, str):
        if value not in aliases:
            raise ValueError(f"{where}: unknown alias {value!r}")
        return aliases[value]
    merged = (base or {}) | _object(value, where, _FIELDS)
    return {k: _token(merged.get(k), f"{where}.{k}") for k in _FIELDS}


def _seat(patch, where, aliases, previous) -> list[dict]:
    _object(patch, where, ("primary", "fallbacks"))
    base = previous[0] if previous else None
    primary = _candidate(patch.get("primary", {}), f"{where}.primary", aliases, base)
    if "fallbacks" not in patch:
        return [primary, *previous[1:]]
    if not isinstance(patch["fallbacks"], list):
        raise ValueError(f"{where}.fallbacks: expected a list")
    return [primary] + [
        _candidate(entry, f"{where}.fallbacks[{i}]", aliases)
        for i, entry in enumerate(patch["fallbacks"])
    ]


def _distinct(entries, where):
    seen = set()
    for entry in entries:
        key = (entry["agent"].casefold(), entry["model"].casefold())
        if key in seen:
            raise ValueError(f"{where}: duplicate agent/model")
        seen.add(key)


def _policy(defaults, project) -> dict:
    # Resolve references only after overlaying aliases, including references in defaults.
    aliases = {}
    for config in (defaults, project):
        _object(config, "models.json", ("aliases", "roles"))
        for name, entry in _object(config.get("aliases", {}), "aliases").items():
            _token(name, "alias")
            aliases[name] = _candidate(entry, f"aliases.{name}", {}, aliases.get(name))

    roles = {}
    for config in (defaults, project):
        for role, value in _object(config.get("roles", {}), "roles", ROLES).items():
            if role in _PANELS:
                _object(value, role, ("seats",))
                patches = _object(value.get("seats"), f"{role}.seats")
            else:
                patches = {"0": value}
            seats = roles.setdefault(role, {})
            for key, patch in patches.items():
                seats[key] = _seat(patch, f"{role}[{key}]", aliases, seats.get(key, []))

    for role, seats in roles.items():
        if not seats or set(seats) != {str(i) for i in range(len(seats))}:
            raise ValueError(f"{role}: seat numbers must start at 0 and be contiguous")
        for key, entries in seats.items():
            _distinct(entries, f"{role}[{key}]")
        _distinct((entries[0] for entries in seats.values()), f"{role} primaries")
    return roles


def _load_policy(release: Path, project: Path) -> dict:
    root = project_root(project)
    if root is None or root != project.resolve():
        raise ValueError("expected an enabled project root")
    return _policy(
        _read(release / "config" / "models.json"),
        _read(root / ".pstack" / "models.json", project_file=True),
    )


def seat_counts(release: Path, project: Path) -> dict[str, int]:
    """Validate a complete policy and report the number of configured seats per role."""
    roles = _load_policy(release, project)
    missing = [role for role in ROLES if role not in roles]
    if missing:
        raise ValueError(f"Missing roles: {missing}")
    return {role: len(roles[role]) for role in ROLES}


def routes(
    release: Path, project: Path, role: str, seat: int = 0, excluded: tuple = ()
) -> list[dict]:
    """Return candidates in preference order for a zero-based seat of an enabled root."""
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}")
    if type(seat) is not int or seat < 0:
        raise ValueError("seat must be a nonnegative integer")
    if not isinstance(excluded, (tuple, list)):
        raise ValueError("excluded must be a sequence of identifiers")
    blocked = {_token(name, "excluded identifier").casefold() for name in excluded}
    roles = _load_policy(release, project)
    entries = roles.get(role, {}).get(str(seat))
    if not entries:
        raise ValueError(f"{role}[{seat}]: seat is not configured")
    eligible = [
        entry for entry in entries
        if all(entry[field].casefold() not in blocked for field in ("vendor", "agent", "model"))
    ]
    if not eligible:
        raise ValueError(f"{role}[{seat}]: no eligible candidate after exclusions")
    return eligible
