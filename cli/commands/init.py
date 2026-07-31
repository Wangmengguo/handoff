"""Install and manage handoff's host integrations."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import sys
import tempfile


PROTOCOL_VERSION = 1
MANIFEST_NAME = "integrations.json"
_KNOWN_LEGACY_AGENT_HASHES = {
    # handoff-ds.toml distributed by the pre-v4 local integration.
    "4e4d18c4dc33502aff007c059660c54588bf126fd11b561a87717f17a41c4f07",
}


class IntegrationConflict(RuntimeError):
    """A destination exists but handoff cannot prove that it owns it."""


@dataclass(frozen=True)
class ArtifactSpec:
    host: str
    kind: str
    source: str
    destination: str


@dataclass(frozen=True)
class IntegrationResult:
    changed: int = 0
    conflicts: int = 0
    retired: int = 0


def _pkg_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _home_path(*parts: str) -> str:
    return os.path.join(os.path.expanduser("~"), *parts)


def _state_dir() -> str:
    return _home_path(".handoff")


def _manifest_path() -> str:
    return os.path.join(_state_dir(), MANIFEST_NAME)


def _short(path: str) -> str:
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def artifact_specs() -> list[ArtifactSpec]:
    """Return the complete, explicit set of package-owned integrations."""
    root = os.path.join(_pkg_root(), "integrations")
    return [
        ArtifactSpec(
            "claude",
            "skill",
            os.path.join(root, "claude", "handoff", "SKILL.md"),
            _home_path(".claude", "skills", "handoff", "SKILL.md"),
        ),
        ArtifactSpec(
            "codex",
            "skill",
            os.path.join(root, "codex", "handoff", "SKILL.md"),
            _home_path(".codex", "skills", "handoff", "SKILL.md"),
        ),
        ArtifactSpec(
            "codex",
            "runner",
            os.path.join(root, "codex", "handoff-runner.toml"),
            _home_path(".codex", "agents", "handoff-runner.toml"),
        ),
    ]


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(128 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_manifest() -> tuple[dict, str]:
    path = _manifest_path()
    if not os.path.lexists(path):
        return {"protocol_version": PROTOCOL_VERSION, "artifacts": []}, "missing"
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get("artifacts", []), list):
            return {}, "invalid"
    except (OSError, ValueError):
        return {}, "invalid"
    if data.get("protocol_version") != PROTOCOL_VERSION:
        return data, "protocol-mismatch"
    return data, "current"


def _load_manifest(*, require_compatible: bool = False) -> dict:
    data, state = _read_manifest()
    if require_compatible and state in {"invalid", "protocol-mismatch"}:
        raise IntegrationConflict(
            f"integration manifest is {state}; use a compatible handoff version "
            "or move the manifest aside after inspecting it"
        )
    return data


def _atomic_write(path: str, data: bytes, mode: int = 0o600) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".handoff-", dir=directory)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _write_manifest(entries: list[dict]) -> None:
    payload = {
        "protocol_version": PROTOCOL_VERSION,
        "artifacts": entries,
    }
    _atomic_write(
        _manifest_path(),
        (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )


def _backup_path(path: str, suffix: str) -> str:
    candidate = path + suffix
    counter = 1
    while os.path.lexists(candidate):
        candidate = f"{path}{suffix}.{counter}"
        counter += 1
    return candidate


def _previous_hashes(*, require_compatible: bool = False) -> dict[str, str]:
    return {
        entry.get("path", ""): entry.get("sha256", "")
        for entry in _load_manifest(require_compatible=require_compatible).get("artifacts", [])
        if isinstance(entry, dict)
    }


def _retire_known_legacy_agent(*, force: bool = False) -> int:
    """Retire only the exact agent previously installed by handoff itself."""
    legacy = _home_path(".codex", "agents", "handoff-ds.toml")
    if not os.path.lexists(legacy):
        return 0
    known = os.path.isfile(legacy) and _sha256(legacy) in _KNOWN_LEGACY_AGENT_HASHES
    if not known and not force:
        raise IntegrationConflict(
            f"legacy path {_short(legacy)} is user-modified or unknown; "
            "rerun with --force to back it up before retirement"
        )
    backup = _backup_path(legacy, ".removed.bak")
    os.rename(legacy, backup)
    print(f"✓ Retired {_short(legacy)} -> {_short(backup)}")
    return 1


def install_integrations(*, force: bool = False) -> IntegrationResult:
    """Install generic host adapters without clobbering unowned files."""
    from ..core import ensure_private_dir

    ensure_private_dir(_state_dir())
    specs = artifact_specs()
    previous = _previous_hashes(require_compatible=True)
    conflicts = []

    for spec in specs:
        if not os.path.isfile(spec.source):
            raise RuntimeError(f"bundled integration missing: {spec.source}")
        if not os.path.lexists(spec.destination):
            continue
        source_hash = _sha256(spec.source)
        current_hash = _sha256(spec.destination) if os.path.isfile(spec.destination) else ""
        previously_installed = previous.get(spec.destination, "")
        if current_hash == source_hash or (
            previously_installed and current_hash == previously_installed
        ):
            continue
        conflicts.append(spec.destination)

    legacy = _home_path(".codex", "agents", "handoff-ds.toml")
    if os.path.lexists(legacy):
        known_legacy = os.path.isfile(legacy) and _sha256(legacy) in _KNOWN_LEGACY_AGENT_HASHES
        if not known_legacy and not force:
            conflicts.append(legacy)

    if conflicts and not force:
        joined = "\n  ".join(_short(path) for path in conflicts)
        raise IntegrationConflict(
            "existing integrations are not managed by this handoff install; "
            f"rerun with --force to back them up:\n  {joined}"
        )

    changed = 0
    entries = []
    for spec in specs:
        source_hash = _sha256(spec.source)
        current_hash = (
            _sha256(spec.destination)
            if os.path.isfile(spec.destination)
            else ""
        )
        if current_hash != source_hash:
            if os.path.lexists(spec.destination):
                backup = _backup_path(spec.destination, ".handoff.bak")
                os.makedirs(os.path.dirname(backup), mode=0o700, exist_ok=True)
                os.rename(spec.destination, backup)
                print(f"✓ Backed up {_short(spec.destination)} -> {_short(backup)}")
            with open(spec.source, "rb") as handle:
                _atomic_write(spec.destination, handle.read())
            changed += 1
            print(f"✓ Installed {_short(spec.destination)}")
        entries.append(
            {
                "host": spec.host,
                "kind": spec.kind,
                "path": spec.destination,
                "sha256": source_hash,
                "protocol_version": PROTOCOL_VERSION,
            }
        )

    retired = _retire_known_legacy_agent(force=force)
    _write_manifest(entries)
    return IntegrationResult(changed=changed, retired=retired)


def integration_status() -> list[dict[str, str]]:
    _manifest, manifest_state = _read_manifest()
    if manifest_state in {"invalid", "protocol-mismatch"}:
        return [
            {
                "host": spec.host,
                "kind": spec.kind,
                "path": spec.destination,
                "state": manifest_state,
            }
            for spec in artifact_specs()
        ]
    previous = _previous_hashes()
    rows = []
    for spec in artifact_specs():
        expected = _sha256(spec.source)
        if not os.path.lexists(spec.destination):
            state = "missing"
        elif not os.path.isfile(spec.destination):
            state = "conflict"
        else:
            actual = _sha256(spec.destination)
            if actual == expected:
                state = "current"
            elif previous.get(spec.destination) == actual:
                state = "upgrade-available"
            else:
                state = "modified"
        rows.append({"host": spec.host, "kind": spec.kind, "path": spec.destination, "state": state})
    return rows


def uninstall_integrations() -> IntegrationResult:
    manifest = _load_manifest(require_compatible=True)
    remaining = []
    changed = 0
    conflicts = 0
    for entry in manifest.get("artifacts", []):
        path = entry.get("path", "")
        installed_hash = entry.get("sha256", "")
        if not path or not os.path.lexists(path):
            continue
        if os.path.isfile(path) and _sha256(path) == installed_hash:
            os.remove(path)
            changed += 1
            print(f"✓ Removed {_short(path)}")
        else:
            conflicts += 1
            remaining.append(entry)
            print(f"! Preserved modified {_short(path)}", file=sys.stderr)
    _write_manifest(remaining)
    return IntegrationResult(changed=changed, conflicts=conflicts)


def _print_plan() -> None:
    from ..config import user_config_path

    print("handoff initialization\n")
    for row in integration_status():
        print(f"  {row['state']:17} {_short(row['path'])}")
    config_path = user_config_path()
    if os.path.isfile(config_path):
        print(f"\nConfig {_short(config_path)} already exists — will not be overwritten.")
    else:
        print(f"\nConfig {_short(config_path)} will be written.")


def run_init(assume_yes: bool = False, force: bool = False) -> None:
    if not assume_yes:
        _print_plan()
        try:
            answer = input("\nType Y to continue, anything else to exit: ").strip()
        except EOFError:
            answer = ""
        if answer.lower() != "y":
            print("handoff: initialization cancelled")
            raise SystemExit(1)

    from ..config import user_config_path, write_default_user_config
    from ..core import DB_DIR, TASKS_DIR, ensure_private_dir

    ensure_private_dir(_state_dir())
    ensure_private_dir(DB_DIR)
    ensure_private_dir(TASKS_DIR)

    wrote_config = write_default_user_config()
    if wrote_config:
        print(f"✓ Wrote {_short(user_config_path())}")
    else:
        print(f"  Config {_short(user_config_path())} already exists (skipped)")
    try:
        os.chmod(user_config_path(), 0o600)
    except OSError:
        pass

    try:
        result = install_integrations(force=force)
    except IntegrationConflict as exc:
        print(f"handoff init: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(f"✓ Integrations ready ({result.changed} changed, {result.retired} retired)")


def cmd_init(args: list[str]) -> None:
    if args and args[0] in ("-h", "--help"):
        print("usage: handoff init [-y|--yes] [--force]")
        return
    assume_yes = False
    force = False
    for arg in args:
        if arg in ("-y", "--yes"):
            assume_yes = True
        elif arg == "--force":
            force = True
        else:
            print(f"handoff: init: unexpected argument '{arg}'", file=sys.stderr)
            raise SystemExit(2)
    run_init(assume_yes=assume_yes, force=force)


def cmd_integrations(args: list[str]) -> None:
    action = args[0] if args else "status"
    force = "--force" in args[1:]
    extras = [arg for arg in args[1:] if arg != "--force"]
    if extras or action not in {"status", "install", "repair", "uninstall"}:
        print(
            "usage: handoff integrations [status|install|repair|uninstall] [--force]",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if action == "status":
        for row in integration_status():
            print(f"{row['state']:17} {row['host']:6} {row['kind']:6} {_short(row['path'])}")
        return
    if action in {"install", "repair"}:
        try:
            install_integrations(force=force)
        except IntegrationConflict as exc:
            print(f"handoff integrations: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        return
    try:
        uninstall_integrations()
    except IntegrationConflict as exc:
        print(f"handoff integrations: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
