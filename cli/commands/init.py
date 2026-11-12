"""Install and manage handoff's host integrations."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
import sys
import tempfile


PROTOCOL_VERSION = 1
MANIFEST_NAME = "integrations.json"
_KNOWN_LEGACY_AGENT_HASHES = {
    # handoff-ds.toml distributed by the pre-v4 local integration.
    "4e4d18c4dc33502aff007c059660c54588bf126fd11b561a87717f17a41c4f07",
}
_KNOWN_LEGACY_SKILL_HASHES = {
    "handoff-codex": "dc0e06bbb7fe0da9faa5a3c1179357ab63a2d04db3c382e2ce9413ca7845c3fa",
    "handoff-ds": "929a67d86eaedf32188464bc491efa17389eaac4fef5d640fa886650e5634ca1",
    "handoff-gemini": "bca6c3ff48519642d1cd158e771ecb6126c4714625b3414270630415dc214f51",
    "handoff-opus": "9da5691f0d9a62fd33946e49415e3085bcaed15ebbe5bca4fe999faa59e2c049",
}
_KNOWN_LEGACY_CODEX_METADATA_HASH = (
    "a1499d95abd8447558c535fe5554adcc3c9b988a0a39264a6283d430effe1e94"
)
_LEGACY_SKILLS_BY_HOST = {
    # v4.0.1 intentionally excluded handoff-opus from Claude Code.
    "claude": ("handoff-codex", "handoff-ds", "handoff-gemini"),
    "codex": ("handoff-codex", "handoff-ds", "handoff-gemini", "handoff-opus"),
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


def _pi_agent_dir() -> str:
    configured = os.environ.get("PI_CODING_AGENT_DIR")
    if configured:
        return os.path.abspath(os.path.expanduser(configured))
    return _home_path(".pi", "agent")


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
            "pi",
            "skill",
            os.path.join(root, "pi", "handoff", "SKILL.md"),
            os.path.join(_pi_agent_dir(), "skills", "handoff", "SKILL.md"),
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


def _manifest_entry_spec(entry: object, specs: list[ArtifactSpec]) -> ArtifactSpec | None:
    """Return the exact current target described by a trustworthy entry."""
    if not isinstance(entry, dict):
        return None
    path = entry.get("path")
    installed_hash = entry.get("sha256")
    spec = next((candidate for candidate in specs if candidate.destination == path), None)
    if (
        spec is None
        or entry.get("host") != spec.host
        or entry.get("kind") != spec.kind
        or entry.get("protocol_version") != PROTOCOL_VERSION
        or not isinstance(installed_hash, str)
        or re.fullmatch(r"[0-9a-f]{64}", installed_hash) is None
    ):
        return None
    return spec


def _require_current_manifest_targets(manifest: dict, specs: list[ArtifactSpec]) -> None:
    invalid = [
        entry
        for entry in manifest.get("artifacts", [])
        if _manifest_entry_spec(entry, specs) is None
    ]
    if invalid:
        raise IntegrationConflict(
            "integration manifest contains an unrecognized or relocated target; "
            "restore the previous host directory setting and uninstall first, "
            "or move the manifest aside after inspecting it"
        )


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


def _legacy_skill_artifacts() -> list[tuple[str, str, str]]:
    """Return exact v4.0.1 destinations, old sources, and distributed hashes."""
    old_root = os.path.join(_pkg_root(), "skills")
    artifacts = []
    for host, names in _LEGACY_SKILLS_BY_HOST.items():
        for name in names:
            relative = ("skills", name, "SKILL.md")
            artifacts.append(
                (
                    _home_path(f".{host}", *relative),
                    os.path.join(old_root, name, "SKILL.md"),
                    _KNOWN_LEGACY_SKILL_HASHES.get(name, ""),
                )
            )
    artifacts.append(
        (
            _home_path(
                ".codex", "skills", "handoff-codex", "agents", "openai.yaml"
            ),
            os.path.join(
                old_root, "handoff-codex", "agents", "openai.yaml"
            ),
            _KNOWN_LEGACY_CODEX_METADATA_HASH,
        )
    )
    return artifacts


def _legacy_artifact_is_known(path: str, old_source: str, known_hash: str) -> bool:
    if os.path.islink(path):
        return os.path.realpath(path) == os.path.abspath(old_source)
    return bool(
        known_hash
        and os.path.isfile(path)
        and _sha256(path) == known_hash
    )


def _legacy_skill_conflicts() -> list[str]:
    return [
        path
        for path, old_source, known_hash in _legacy_skill_artifacts()
        if os.path.lexists(path)
        and not _legacy_artifact_is_known(path, old_source, known_hash)
    ]


def _retire_known_legacy_skills() -> int:
    retired = 0
    for path, old_source, known_hash in _legacy_skill_artifacts():
        if not os.path.lexists(path):
            continue
        if not _legacy_artifact_is_known(path, old_source, known_hash):
            continue
        backup = _backup_path(path, ".removed.bak")
        os.rename(path, backup)
        retired += 1
        print(f"✓ Retired {_short(path)} -> {_short(backup)}")
    return retired


def install_integrations(*, force: bool = False) -> IntegrationResult:
    """Install generic host adapters without clobbering unowned files."""
    from ..core import ensure_private_dir

    ensure_private_dir(_state_dir())
    specs = artifact_specs()
    manifest = _load_manifest(require_compatible=True)
    _require_current_manifest_targets(manifest, specs)
    previous = _previous_hashes(require_compatible=True)
    conflicts = []

    legacy_skill_conflicts = _legacy_skill_conflicts()
    if legacy_skill_conflicts:
        joined = "\n  ".join(_short(path) for path in legacy_skill_conflicts)
        raise IntegrationConflict(
            "legacy integrations are user-modified or unknown and were preserved; "
            "move them aside after inspecting them:\n  " + joined
        )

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
    retired += _retire_known_legacy_skills()
    _write_manifest(entries)
    return IntegrationResult(changed=changed, retired=retired)


def integration_status() -> list[dict[str, str]]:
    manifest, manifest_state = _read_manifest()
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
        relocated = any(
            isinstance(entry, dict)
            and entry.get("host") == spec.host
            and entry.get("kind") == spec.kind
            and entry.get("path") != spec.destination
            for entry in manifest.get("artifacts", [])
        )
        if relocated:
            state = "path-mismatch"
        elif not os.path.lexists(spec.destination):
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
    specs = artifact_specs()
    remaining = []
    changed = 0
    conflicts = 0
    for entry in manifest.get("artifacts", []):
        if not isinstance(entry, dict):
            conflicts += 1
            remaining.append(entry)
            print("! Preserved invalid manifest entry", file=sys.stderr)
            continue
        path = entry.get("path", "")
        installed_hash = entry.get("sha256", "")
        if _manifest_entry_spec(entry, specs) is None:
            conflicts += 1
            remaining.append(entry)
            label = _short(path) if isinstance(path, str) and path else "<invalid entry>"
            print(f"! Preserved unrecognized {label}", file=sys.stderr)
            continue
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
