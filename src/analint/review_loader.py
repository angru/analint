"""Load a trusted historical entry in a disposable Git tree and fresh interpreter."""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import os
import pickle
import signal
import subprocess
import sys
import sysconfig
import tempfile
import unicodedata
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from pathlib import Path
from time import monotonic
from types import CodeType, ModuleType
from typing import TYPE_CHECKING, Any

from analint.loader.python_loader import resolve_entry
from analint.validator.selection import SelectionError

if TYPE_CHECKING:
    from analint.reporter.base import ValidationResult
    from analint.validator.engine import PreparedModel

_RUNTIME_ROOTS: list[Path] | None = None
_LOADED_SOURCES: dict[Path, bytes] = {}


def git(root: Path, *args: str, data: bytes | None = None, timeout: float | None = None) -> bytes:
    from analint.validator.run_budget import current_budget

    budget = current_budget.get()
    if budget is not None:
        timeout = max(0, budget.until - monotonic())
    try:
        process = subprocess.run(
            ["git", "--literal-pathspecs", *args],
            cwd=root,
            input=data,
            capture_output=True,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if budget is not None:
            budget.expired = True
            budget.poll()
        raise
    except OSError as exc:
        raise SelectionError(f"--base: {exc}") from exc
    if process.returncode:
        raise SelectionError(f"--base: {process.stderr.decode(errors='replace').strip()}")
    return process.stdout


def revision(path: Path, base: str) -> tuple[Path, Path, str]:
    entry = resolve_entry(path)
    root = Path(
        os.fsdecode(git(entry.parent, "rev-parse", "--show-toplevel").rstrip(b"\n"))
    ).resolve()
    commit = (
        git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
        .decode()
        .strip()
    )
    return root, entry.relative_to(root), commit


def materialize(root: Path, commit: str, target: Path) -> None:
    entries = []
    names: dict[str, str] = {}
    for row in git(root, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if not row:
            continue
        header, raw = row.split(b"\t", 1)
        mode, kind, oid = header.split()
        name = os.fsdecode(raw)
        parts = name.split("/")
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise SelectionError(f"--base: unsupported Git entry {name}")
        if any(part in ("", ".", "..") or part.casefold() == ".git" for part in parts):
            raise SelectionError(f"--base: unsafe Git path {name}")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            canonical = unicodedata.normalize("NFC", prefix).casefold()
            if names.setdefault(canonical, prefix) != prefix:
                raise SelectionError(f"--base: colliding Git path {name}")
        entries.append((name, oid, mode))
    blobs = git(root, "cat-file", "--batch", data=b"".join(oid + b"\n" for _, oid, _ in entries))
    offset = 0
    for name, oid, mode in entries:
        end = blobs.index(b"\n", offset)
        actual, kind, size = blobs[offset:end].split()
        if actual != oid or kind != b"blob":
            raise SelectionError(f"--base: missing Git blob {name}")
        offset = end + 1
        end = offset + int(size)
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(blobs[offset:end])
        if mode == b"100755":
            path.chmod(0o755)
        if blobs[end : end + 1] != b"\n":
            raise SelectionError(f"--base: incomplete Git blob {name}")
        offset = end + 1


def runtime_roots() -> list[Path]:
    if _RUNTIME_ROOTS is not None:
        return _RUNTIME_ROOTS
    paths = sysconfig.get_paths()
    return [Path(paths[name]).resolve() for name in ("stdlib", "platstdlib", "purelib", "platlib")]


def runtime_path(path: Path) -> bool:
    return path.is_relative_to(Path(__file__).resolve().parent) or any(
        path.is_relative_to(root) for root in runtime_roots()
    )


def project_modules(root: Path) -> list[ModuleType]:
    result = []
    for module in list(sys.modules.values()):
        if not isinstance(module, ModuleType):
            continue
        filename = vars(module).get("__file__")
        if not filename or not Path(filename).absolute().is_relative_to(root):
            continue
        file = Path(filename).absolute()
        if not runtime_path(file.resolve()):
            result.append(module)
    return result


class HistoricalFinder(importlib.abc.MetaPathFinder):
    """Prevent editable finders and ordinary imports from falling back to project files."""

    def __init__(self, tree: Path, project_names: set[str]) -> None:
        self.tree = tree
        self.project_names = project_names
        self.finders = tuple(sys.meta_path)

    def find_spec(
        self, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        for finder in self.finders:
            spec = finder.find_spec(fullname, path, target)
            if spec is None:
                continue
            origins = list(spec.submodule_search_locations or [])
            if spec.origin not in (None, "built-in", "frozen"):
                origins.append(spec.origin)
            if any(
                not (
                    Path(origin).resolve().is_relative_to(self.tree)
                    or (fullname not in self.project_names and runtime_path(Path(origin).resolve()))
                )
                for origin in origins
            ):
                raise ImportError(
                    f"Historical import {fullname} has an origin outside the Git tree"
                )
            return spec
        return None


def describe_prepared(prepared: PreparedModel, root: Path, entry: Path) -> dict:
    from analint.reporter.base import Code
    from analint.review_snapshot import snapshot
    from analint.review_source import sources
    from analint.validator.engine import _unloaded_file_warnings

    if prepared.load_errors or prepared.spec is None:
        raise SelectionError(
            "--base: historical model could not load: " + "; ".join(map(str, prepared.load_errors))
        )
    modules = project_modules(root)
    syntax, reasons = sources(root, modules, _LOADED_SOURCES)
    local_names = {module.__name__ for module in modules}
    for module in prepared.modules:
        if module not in modules:
            reasons.append(f"Unverified origin: {module.__name__}")
    for module in modules:
        # The normal loader's collected closure excludes parent initializers
        # outside the entry directory. Identity requires their origins too.
        package = module.__package__ or ""
        while package:
            if package not in local_names:
                reasons.append(f"Unverified package origin: {package}")
            package = package.rpartition(".")[0]
    return {
        **snapshot(prepared.spec, root),
        "syntax": syntax,
        "source_reasons": reasons,
        "warnings": sorted(
            {
                (str(f.code), f.location, f.message.replace(str(root) + os.sep, ""))
                for f in [
                    # The ordinary report keeps the requested path spelling.
                    # Compare unloaded warnings only from the resolved entry.
                    *(f for f in prepared.structural_findings if f.code == Code.ORPHAN),
                    *_unloaded_file_warnings(entry.parent, prepared.modules),
                ]
            }
        ),
    }


def loaded_snapshot(entry: Path, root: Path) -> dict:
    from analint.validator.engine import prepare_model

    return describe_prepared(prepare_model(entry), root, resolve_entry(entry))


def run_worker(directory: Path, payload: dict, cwd: Path, timeout: float) -> Any:
    """Separate result file prevents user-module stdout from corrupting the protocol."""
    request = directory / "request.pickle"
    response = directory / "response.pickle"
    payload["runtime_roots"] = runtime_roots()
    payload["analint_origin"] = Path(__file__).resolve().parent
    request.write_bytes(pickle.dumps(payload))
    package = Path(__file__).resolve().parents[1]
    bootstrap = (
        "import sys; sys.path.insert(0,sys.argv[1]); sys.path.extend(sys.argv[3:]); "
        "from analint.review_loader import worker; sys.path.pop(0); worker(sys.argv[2])"
    )
    with (directory / "worker.log").open("wb") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                *(["-" + "O" * sys.flags.optimize] if sys.flags.optimize else []),
                *(["-S"] if payload["historical"] else []),
                "-B",
                "-X",
                f"pycache_prefix={directory / 'bytecode'}",
                "-c",
                bootstrap,
                str(package),
                str(request),
                *map(str, runtime_roots()),
            ],
            cwd=cwd,
            stdout=log,
            stderr=log,
            start_new_session=not payload["historical"],
        )
        try:
            process.wait(timeout=max(0, timeout))
        except BaseException:
            try:
                if payload["historical"]:
                    process.kill()
                else:
                    os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
    if process.returncode or not response.is_file():
        raise SelectionError(f"--base: worker exited with status {process.returncode}")
    status, result = pickle.loads(response.read_bytes())
    if status == "error":
        raise SelectionError(result)
    return result


def worker(request: str) -> None:
    path = Path(request)
    payload = pickle.loads(path.read_bytes())
    root = payload["root"]
    if Path(__file__).resolve().parent != payload["analint_origin"]:
        path.with_name("response.pickle").write_bytes(
            pickle.dumps(("error", "--base: different Analint installation in worker"))
        )
        return
    global _RUNTIME_ROOTS
    _RUNTIME_ROOTS = payload["runtime_roots"]
    # Record the source seen by the normal loader before executing it. A spec
    # that rewrites its own source cannot establish declarative identity.
    get_code = importlib.machinery.SourceFileLoader.get_code

    def recorded_code(self: importlib.machinery.SourceFileLoader, fullname: str) -> CodeType | None:
        source = Path(self.path).absolute()
        if source.is_relative_to(root) and not runtime_path(source.resolve()):
            data = source.read_bytes()
            _LOADED_SOURCES[source] = data
            return self.source_to_code(data, str(source))
        return get_code(self, fullname)

    importlib.machinery.SourceFileLoader.get_code = recorded_code  # ty: ignore[invalid-assignment]
    sys.path[:0] = payload["paths"]
    if payload["historical"]:
        sys.meta_path[:] = [HistoricalFinder(root, payload.get("project_names", set()))]
        original = payload.get("original_root")
        if original is not None:
            temporary = path.parent.parent

            def prevent_current_reads(event: str, args: tuple) -> None:
                if event == "open" and isinstance(args[0], (str, bytes)):
                    file = Path(os.fsdecode(args[0])).resolve()
                    if file.is_relative_to(original) and not (
                        file.is_relative_to(temporary) or runtime_path(file)
                    ):
                        raise PermissionError(f"Historical access to current project: {file}")

            sys.addaudithook(prevent_current_reads)
    try:
        if "options" in payload:
            from analint.full_review import review_current

            result = review_current(payload)
        else:
            result = loaded_snapshot(payload["entry"], root)
        response = ("ok", result)
    except (SelectionError, OSError, ValueError) as exc:
        response = ("error", str(exc))
    path.with_name("response.pickle").write_bytes(pickle.dumps(response))


def import_paths(root: Path, target: Path, *, historical: bool) -> list[str]:
    paths = []
    for value in sys.path:
        path = Path(value or os.getcwd()).resolve()
        if runtime_path(path):
            continue
        if path.is_relative_to(root):
            paths.append(str(target / path.relative_to(root)))
        elif not historical and path != Path(__file__).resolve().parents[1]:
            paths.append(str(path))
    return paths


def historical_snapshot(root: Path, entry: Path, commit: str, directory: Path, end: float) -> dict:
    # A Git root may itself be a package. Its basename participates in the
    # qualified import name and must survive the move into the disposable tree.
    tree = directory / "history" / root.name
    tree.mkdir(parents=True)
    materialize(root, commit, tree)
    cwd = Path.cwd()
    historical_cwd = tree / cwd.relative_to(root) if cwd.is_relative_to(root) else tree
    historical_cwd.mkdir(parents=True, exist_ok=True)
    worker_dir = directory / "before"
    worker_dir.mkdir()
    try:
        return run_worker(
            worker_dir,
            {
                "root": tree,
                "entry": tree / entry,
                "historical": True,
                "paths": import_paths(root, tree, historical=True),
                "original_root": root,
                "project_names": {module.__name__ for module in project_modules(root)},
            },
            historical_cwd,
            end - monotonic(),
        )
    except subprocess.TimeoutExpired:
        from analint.validator.run_budget import current_budget

        budget = current_budget.get()
        assert budget is not None
        budget.expired = True
        budget.poll()
        raise


def checkpoint(directory: Path, result: ValidationResult) -> None:
    pending = directory / "checkpoint.tmp"
    pending.write_bytes(pickle.dumps(result))
    pending.replace(directory / "checkpoint.pickle")


def validate_full(
    path: Path, base: str, options: dict, deadline: float | None, coverage: float | None
) -> ValidationResult:
    import math

    from analint.loader.python_loader import LoadError
    from analint.reporter.base import ValidationResult

    seconds = 5 if deadline is None else deadline
    for value in (seconds, coverage):
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise SelectionError("time limits must be finite positive seconds")
    started = monotonic()
    end = started + seconds
    try:
        entry = resolve_entry(path)
    except LoadError as exc:
        return ValidationResult("__empty__", "(no spec found)", load_errors=[str(exc)])
    # Resolve the current import environment without requiring a valid revision
    # before the current model has loaded.
    with tempfile.TemporaryDirectory(prefix="analint-review-") as temp:
        # The entry loader resolves paths, including macOS's /var and /tmp
        # aliases. Both workers must use that same canonical historical root.
        directory = Path(temp).resolve()
        try:
            try:
                root = Path(
                    os.fsdecode(
                        git(
                            entry.parent,
                            "rev-parse",
                            "--show-toplevel",
                            timeout=max(0, end - monotonic()),
                        ).rstrip(b"\n")
                    )
                ).resolve()
            except SelectionError:
                root = entry.parent
            result = run_worker(
                directory,
                {
                    "root": root,
                    "entry": entry,
                    "path": path.absolute(),
                    "historical": False,
                    "paths": import_paths(root, root, historical=False),
                    "directory": directory,
                    "base": base,
                    "options": options,
                    "end": end,
                    "coverage": coverage,
                },
                Path.cwd(),
                end - monotonic() + 0.3,
            )
            if result.interruption is not None:
                result.interruption["elapsed_seconds"] = monotonic() - started
            return result
        except subprocess.TimeoutExpired:
            saved = directory / "checkpoint.pickle"
            result = (
                pickle.loads(saved.read_bytes())
                if saved.is_file()
                else ValidationResult("__partial__", "loading model")
            )
            if result.change_review is not None and "rule_deletions" in result.change_review:
                from analint.full_review import mark_edited_checks
                from analint.property_trials import finish_deletion_trials

                finish_deletion_trials(result.change_review)
                mark_edited_checks(result.change_review)
            result.interruption = {
                "limit": "deadline",
                "stage": "worker",
                "location": "fresh model process",
                "backend": None,
                "pending_checks": [],
                "pending_actions": [],
                "pending_change_rules": [],
                "elapsed_seconds": monotonic() - started,
                "obligation": "fresh model process",
                "attempts": [],
                "root_decisions": [],
            }
            return result
