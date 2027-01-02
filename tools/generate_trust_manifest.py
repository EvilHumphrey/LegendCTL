"""Generate the frozen-build trust record after PyInstaller has collected its payload."""

from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any


_SCRIPT_REPO_ROOT = Path(__file__).resolve().parents[1]
_MANIFEST_RELATIVE_PATH = Path("_internal") / "zd_app" / "trust_manifest.json"


class ManifestBuildError(RuntimeError):
    """A source or payload condition that must fail the release build closed."""


def generate_manifest(
    *,
    dist_root: str | Path,
    repo_root: str | Path,
    generated_at: datetime | None = None,
    scanner_repo_root: str | Path | None = None,
    source_commit: str | None = None,
    source_commit_short: str | None = None,
) -> Path:
    """Write one deterministic record and return its path.

    ``scanner_repo_root`` keeps the unit tests hermetic: their miniature source
    trees are scanned with this repository's real scanner implementation rather
    than a copied ruleset. The release CLI leaves it unset, so both roots are the
    actual repository being built.
    """

    repository = Path(repo_root).resolve()
    distribution = Path(dist_root).resolve()
    scanners = _load_real_scanners(
        Path(scanner_repo_root).resolve()
        if scanner_repo_root is not None
        else repository
    )
    manifest_path = distribution / _MANIFEST_RELATIVE_PATH
    document = _build_document(
        repository=repository,
        distribution=distribution,
        manifest_path=manifest_path,
        scanners=scanners,
        generated_at=generated_at,
        source_commit=source_commit,
        source_commit_short=source_commit_short,
    )
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(manifest_path, document)
    return manifest_path


def _build_document(
    *,
    repository: Path,
    distribution: Path,
    manifest_path: Path,
    scanners: dict[str, Any],
    generated_at: datetime | None,
    source_commit: str | None = None,
    source_commit_short: str | None = None,
) -> dict[str, object]:
    if not distribution.is_dir():
        raise ManifestBuildError(f"distribution root is missing: {distribution}")

    package_root = repository / "zd_app"
    entry_module = repository / "main_zd.py"
    scan = scanners["collect_static_scan"](package_root, entry_module)
    integrity = scan.integrity
    network_findings = scanners["scan_network_imports"](package_root, _scan=scan)
    browser_handoffs = scanners["scan_browser_handoffs"](package_root, _scan=scan)
    driver_findings = scanners["scan_driver_footprint"](package_root, _scan=scan)

    if not integrity.readable:
        raise ManifestBuildError("source package tree is unreadable")
    if integrity.parse_failures:
        raise ManifestBuildError(
            "source parse failures: " + ", ".join(integrity.parse_failures)
        )
    if integrity.python_file_count == 0:
        raise ManifestBuildError("source scan found no Python files")
    if not integrity.entry_module_scanned:
        raise ManifestBuildError("source scan did not include main_zd.py")
    if network_findings:
        raise ManifestBuildError("network import findings are not permitted")
    if driver_findings:
        raise ManifestBuildError("driver or virtual-device findings are not permitted")
    injection_findings = _scan_input_injection(
        entry_module,
        package_root,
        scanners["imported_source_files"],
        scanners["dynamic_import_names"],
    )
    if injection_findings:
        raise ManifestBuildError(
            "input-injection surface in shipped import closure: "
            + ", ".join(injection_findings)
        )

    # A raw Git export deliberately has no .git directory. Its orchestrator
    # supplies the verified full object ID; never infer it from a parent repo.
    build_commit = source_commit if source_commit is not None else _git(repository, "rev-parse", "HEAD")
    if not _is_hex(build_commit, length=40):
        raise ManifestBuildError("git rev-parse HEAD did not return a full commit SHA")
    build_commit_short = build_commit if source_commit is not None else _git(repository, "rev-parse", "--short", "HEAD")
    if source_commit_short is not None:
        if (
            source_commit is None
            or not 4 <= len(source_commit_short) <= len(build_commit)
            or not build_commit.startswith(source_commit_short)
        ):
            raise ManifestBuildError("verified short commit does not match source identity")
        build_commit_short = source_commit_short
    version, patched_commit = _version_metadata(repository / "zd_app" / "version.py")
    if not patched_commit or patched_commit != build_commit_short:
        raise ManifestBuildError(
            "zd_app/version.py build commit does not match source identity"
        )

    source_files = _source_files(scan.files, repository)
    payload_files = _payload_files(distribution, manifest_path)
    moment = generated_at or datetime.now(timezone.utc)
    return {
        "schema": 1,
        "version": version,
        "build_commit": build_commit,
        "build_commit_short": build_commit_short,
        "build_date": moment.astimezone().date().isoformat(),
        "generated_at": moment.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "source_scan": {
            "ruleset": {
                "network_roots": list(scanners["network_import_roots"]),
                "driver_suffixes": list(scanners["driver_artifact_suffixes"]),
                "virtual_device_tokens": list(scanners["virtual_device_name_tokens"]),
                "input_injection_gate": "main_zd import closure AST",
            },
            "python_file_count": integrity.python_file_count,
            "parse_failures": list(integrity.parse_failures),
            "entry_module_scanned": integrity.entry_module_scanned,
            "network_import_findings": [
                {
                    "relative_path": finding.relative_path,
                    "line": finding.line,
                    "module": finding.module,
                }
                for finding in network_findings
            ],
            "browser_handoffs": [
                {
                    "relative_path": handoff.relative_path,
                    "line": handoff.line,
                    "call": handoff.call,
                }
                for handoff in browser_handoffs
            ],
            "driver_footprint_findings": [
                {
                    "relative_path": finding.relative_path,
                    "reason": finding.reason,
                }
                for finding in driver_findings
            ],
            "source_files": source_files,
        },
        "payload_files": payload_files,
    }


def _load_real_scanners(repo_root: Path) -> dict[str, Any]:
    # The scanners must come from the code being built; this avoids a release
    # helper silently drifting from the in-app scan rules.
    sys.path.insert(0, str(repo_root))
    from zd_app.services.trust_self_check import (  # noqa: PLC0415
        DRIVER_ARTIFACT_SUFFIXES,
        NETWORK_IMPORT_ROOTS,
        VIRTUAL_DEVICE_NAME_TOKENS,
        _collect_static_scan,
        _dynamic_import_names,
        _imported_source_files,
        scan_browser_handoffs,
        scan_driver_footprint,
        scan_network_imports,
    )

    return {
        "collect_static_scan": _collect_static_scan,
        "dynamic_import_names": _dynamic_import_names,
        "imported_source_files": _imported_source_files,
        "scan_network_imports": scan_network_imports,
        "scan_browser_handoffs": scan_browser_handoffs,
        "scan_driver_footprint": scan_driver_footprint,
        "network_import_roots": NETWORK_IMPORT_ROOTS,
        "driver_artifact_suffixes": DRIVER_ARTIFACT_SUFFIXES,
        "virtual_device_name_tokens": VIRTUAL_DEVICE_NAME_TOKENS,
    }


_INJECTION_NAMES = frozenset({"SendInput", "SetCursorPos", "mouse_event", "keybd_event"})
_AUTOMATION_ROOTS = frozenset({
    "pyautogui", "pynput", "keyboard", "mouse", "pydirectinput", "pywinauto",
    "pyscreeze", "autopy", "ahk", "win32api", "win32con", "win32gui",
})


def _scan_input_injection(
    entry_module: Path,
    package_root: Path,
    imported_source_files: Any,
    dynamic_import_names: Any,
) -> list[str]:
    """Fail the build for injection APIs in source reachable from main_zd.py.

    The trust scanner's first-party import resolver supplies the same closure
    used for its network gate. Never use the package-wide parsed set here: it
    includes legacy modules that the entry point does not import or ship.
    """
    entry_module = entry_module.resolve()
    package_root = package_root.resolve()
    try:
        entry_tree = ast.parse(entry_module.read_text(encoding="utf-8-sig"), filename=str(entry_module))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        raise ManifestBuildError(f"cannot scan entry module for input injection: {exc}") from exc
    seed = [(SimpleNamespace(path=entry_module), entry_tree)]
    closure = imported_source_files(seed, package_root, include_package=True)
    if not closure.complete or any(tree is None for _, tree in closure.files):
        raise ManifestBuildError("input-injection import closure is unreadable")
    repo_root = package_root.parent.resolve()
    findings: list[str] = []
    for path, tree in [seed[0], *closure.files]:
        try:
            relative = path.path.resolve().relative_to(repo_root).as_posix()
        except ValueError as exc:
            raise ManifestBuildError("input-injection source escaped repository") from exc
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    aliases[alias.asname or alias.name.split(".")[0]] = alias.name
                    if alias.name.split(".")[0].lower() in _AUTOMATION_ROOTS:
                        findings.append(f"{relative}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.level == 0:
                    root = node.module.split(".")[0]
                    if root.lower() in _AUTOMATION_ROOTS:
                        findings.append(f"{relative}:{node.lineno} import {node.module}")
                for alias in node.names:
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        for parts, lineno in dynamic_import_names(tree):
            if parts and parts[0].lower() in _AUTOMATION_ROOTS:
                findings.append(f"{relative}:{lineno} import {'.'.join(parts)}")
        for node in ast.walk(tree):
            candidate_names: list[str] = []
            if isinstance(node, ast.Attribute):
                candidate_names.append(node.attr)
            elif isinstance(node, ast.Name):
                candidate_names.append(aliases.get(node.id, node.id).rsplit(".", 1)[-1])
            elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                candidate_names.append(node.slice.value)
            elif isinstance(node, ast.Call):
                accessor = (
                    aliases.get(node.func.id, node.func.id).rsplit(".", 1)[-1]
                    if isinstance(node.func, ast.Name)
                    else node.func.attr if isinstance(node.func, ast.Attribute) else None
                )
                if accessor == "attrgetter":
                    for arg in node.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            candidate_names.extend(arg.value.split("."))
                elif accessor in {"getattr", "__getattr__", "__getattribute__"}:
                    index = 1 if accessor == "getattr" else 0
                    if len(node.args) > index and isinstance(node.args[index], ast.Constant) and isinstance(node.args[index].value, str):
                        candidate_names.append(node.args[index].value)
                # Catch ctypes prototype binding: proto(("SendInput", user32))
                # or ctypes.WINFUNCTYPE(...)(("SendInput", user32)).
                bound_name = _ctypes_prototype_bound_name(node, aliases)
                if bound_name is not None:
                    candidate_names.append(bound_name)
            for name in candidate_names:
                if name in _INJECTION_NAMES:
                    findings.append(f"{relative}:{node.lineno} {name}")
    return sorted(set(findings))


_CTYPES_PROTO_FACTORIES = frozenset({"WINFUNCTYPE", "CFUNCTYPE", "PYFUNCTYPE"})
_NON_CTYPES_CALL_NAMES = frozenset({
    "print", "tuple", "list", "set", "frozenset", "dict",
    "str", "repr", "format", "len", "sorted", "reversed",
    "enumerate", "zip", "any", "all", "min", "max",
})
_NON_CTYPES_METHOD_NAMES = frozenset({
    "append", "extend", "add", "insert", "remove", "discard",
    "info", "debug", "warning", "error", "critical", "exception",
    "write", "writelines", "format", "join",
})


def _resolve_call_name(expr: ast.expr, aliases: dict[str, str]) -> str | None:
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id, expr.id).rsplit(".", 1)[-1]
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _ctypes_prototype_bound_name(node: ast.Call, aliases: dict[str, str]) -> str | None:
    """Return the symbol name when ``node`` looks like a ctypes prototype binding.

    Matches direct factory calls ``ctypes.WINFUNCTYPE(...)(("SendInput", user32))``
    and bound prototype calls ``proto(("SendInput", user32))`` where the first
    argument is a 2-tuple ``(symbol_name_str, non_literal_lib_expr)`` and the
    callee is not a benign builtin/logging/collection helper.
    """

    if not node.args:
        return None
    first_arg = node.args[0]
    if not isinstance(first_arg, (ast.Tuple, ast.List)) or len(first_arg.elts) != 2:
        return None
    sym_node, lib_node = first_arg.elts
    if not (isinstance(sym_node, ast.Constant) and isinstance(sym_node.value, str)):
        return None
    if isinstance(lib_node, ast.Constant):
        return None

    func = node.func
    if isinstance(func, ast.Name) and _resolve_call_name(func, aliases) in _NON_CTYPES_CALL_NAMES:
        return None
    if isinstance(func, ast.Attribute) and func.attr in _NON_CTYPES_METHOD_NAMES:
        return None
    return sym_node.value


def _source_files(scan_files: tuple[object, ...], repository: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for source in scan_files:
        path = source.path
        if path.suffix.lower() != ".py":
            continue
        try:
            relative_path = path.relative_to(repository).as_posix()
        except ValueError as exc:
            raise ManifestBuildError(f"source file escaped repository: {path}") from exc
        files[relative_path] = _sha256_file(path)
    if not files:
        raise ManifestBuildError("source scan produced no hashable Python files")
    return dict(sorted(files.items()))


def _payload_files(distribution: Path, manifest_path: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    try:
        payload_paths = tuple(path for path in distribution.rglob("*") if path.is_file())
    except OSError as exc:
        raise ManifestBuildError(f"payload tree is unreadable: {exc}") from exc
    for path in sorted(payload_paths):
        if path == manifest_path:
            continue
        try:
            relative_path = path.relative_to(distribution).as_posix()
        except ValueError as exc:
            raise ManifestBuildError(f"payload file escaped distribution: {path}") from exc
        files[relative_path] = _sha256_file(path)
    if not files:
        raise ManifestBuildError("payload tree has no files to hash")
    return dict(sorted(files.items()))


def _version_metadata(version_path: Path) -> tuple[str, str]:
    try:
        tree = ast.parse(version_path.read_text(encoding="utf-8"), filename=str(version_path))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        raise ManifestBuildError(f"cannot read version metadata: {exc}") from exc
    values: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name) or target.id not in {
                "__version__",
                "__build_commit__",
            }:
                continue
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                continue
            if isinstance(value, str):
                values[target.id] = value
    version = values.get("__version__")
    if not version:
        raise ManifestBuildError("zd_app/version.py does not define __version__")
    return version, values.get("__build_commit__", "")


def _git(repository: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ManifestBuildError(f"git {' '.join(args)} failed: {exc}") from exc
    return result.stdout.strip()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ManifestBuildError(f"cannot hash {path}: {exc}") from exc
    return digest.hexdigest()


def _is_hex(value: str, *, length: int) -> bool:
    return len(value) == length and all(
        character in "0123456789abcdefABCDEF" for character in value
    )


def _write_json(path: Path, document: dict[str, object]) -> None:
    rendered = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(rendered)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-root", required=True, type=Path)
    parser.add_argument("--repo-root", required=True, type=Path)
    parser.add_argument("--source-commit", help="Verified full commit of a raw source export")
    parser.add_argument("--source-commit-short", help="Verified Git abbreviation of --source-commit")
    args = parser.parse_args(argv)
    try:
        generate_manifest(dist_root=args.dist_root, repo_root=args.repo_root,
                          source_commit=args.source_commit,
                          source_commit_short=args.source_commit_short)
    except ManifestBuildError as exc:
        print(f"trust manifest failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
