"""Load a trusted historical entry in a disposable Git tree and fresh interpreter."""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.abc
import importlib.machinery
import inspect
import os
import pickle
import signal
import subprocess
import sys
import sysconfig
import tempfile
import unicodedata
from collections import namedtuple
from collections.abc import Callable, Mapping, Sequence, Set
from importlib.machinery import ModuleSpec
from pathlib import Path
from threading import Thread
from time import monotonic
from types import CodeType, FunctionType, MethodType, ModuleType
from typing import TYPE_CHECKING, Any

from analint.loader.python_loader import resolve_entry
from analint.review_snapshot import DISPLAY
from analint.review_source import sources
from analint.validator.selection import SelectionError

if TYPE_CHECKING:
    from analint.reporter.base import ValidationResult
    from analint.validator.engine import PreparedModel

_RUNTIME_ROOTS: list[Path] | None = None
_LOADED_SOURCES: dict[Path, bytes] = {}
_CALLS: dict[str, dict] = {}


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


def git_root(path: Path, timeout: float | None = None) -> Path:
    raw = git(path.parent, "rev-parse", "--show-toplevel", timeout=timeout)
    return Path(os.fsdecode(raw.rstrip(b"\n"))).resolve()


def revision(path: Path, base: str) -> tuple[Path, Path, str]:
    root = git_root(path)
    commit = git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
    return root, path.relative_to(root), commit.decode().strip()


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
        filename = vars(module).get("__file__") if isinstance(module, ModuleType) else None
        if filename:
            file = Path(filename).absolute()
            if file.is_relative_to(root) and not runtime_path(file.resolve()):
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


class Observation:
    """Record file inputs and uncertainty while trusted project code runs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.active = False
        self.reads: dict[str, str | None] = {}
        self.direct_reads: set[str] = set()
        self.reasons: set[str] = set()
        self.codes: set[CodeType] = set()
        self.observed_display: set[str] = set()
        from pydantic import main as pydantic_main

        from analint import Field
        from analint.models.param import bind_action, instantiate_action
        from analint.models.root import model_nodes

        metadata = {}
        for cls, fields in {Field: {"description"}, **DISPLAY}.items():
            parameters = inspect.signature(cls).parameters.values()
            positional = [
                p.name for p in parameters if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
            ]
            metadata[cls] = {(name, name) for name in fields} | {
                (i, name) for i, name in enumerate(positional) if name in fields
            }

        def constructor(cls: Any) -> tuple:
            members = tuple((name, id(value)) for name, value in vars(cls).items())
            methods = (cls, cls.__init__, cls.__new__)
            return members, tuple((method, getattr(method, "__code__", None)) for method in methods)

        reflection = (*DISPLAY, object, pydantic_main.BaseModel, object.__getattribute__)
        monitoring = sys.monitoring
        monitoring.use_tool_id(4, "analint review")

        def call(code: CodeType, offset: int, target: Any, arg: Any) -> None:
            if isinstance(target, MethodType) and target.__func__ is Thread.start:
                self.reasons.add("Cannot track all file reads in project threads")
            if any(arg is obj for obj in reflection):
                self.observed_display.update(*DISPLAY.values())
            elif type(arg) in DISPLAY and not (
                isinstance(target, (FunctionType, MethodType, type))
                and str(target.__module__).startswith("analint.")
            ):
                self.observed_display.update(DISPLAY[type(arg)])
            site = tuple(list(code.co_positions())[offset // 2])
            fields = next((fields for cls, fields in metadata.items() if target is cls), set())
            if fields and constructor(target) != constructors[target]:
                self.reasons.add(f"Runtime constructor changed: {target.__name__}")
            calls = _CALLS.setdefault(code.co_filename, {})
            calls[site] = calls.get(site, fields) & fields

        events = monitoring.events
        monitoring.register_callback(4, events.CALL, call)

        def entered(code: CodeType, offset: int) -> Any:
            frame = sys._getframe(1)
            if code not in self.codes and frame.f_globals.get("__name__", "").startswith(
                ("analint.", "pydantic.")
            ):
                return monitoring.DISABLE
            if self.active and code in self.codes and self.project_caller(constructor_codes):
                self.observed_display.update(*DISPLAY.values())
            elif self.active:
                for value in frame.f_locals.values():
                    if type(value) in DISPLAY and self.project_caller():
                        self.observed_display.update(DISPLAY[type(value)])
            return None

        monitoring.register_callback(4, events.PY_START, entered)
        monitoring.register_callback(4, events.PY_RESUME, entered)
        monitoring.set_events(4, events.PY_START | events.PY_RESUME)

        # These operations traverse, copy or assign records without exposing display text.
        plumbing = {
            model_nodes.__code__,
            instantiate_action.__code__,
            pydantic_main.BaseModel.__setattr__.__code__,
        }
        if setter := getattr(pydantic_main, "_model_field_setattr_handler", None):
            plumbing.add(setter.__code__)

        def watch(fields: set[str]) -> Callable:
            inspected = fields | {"__dict__", "__pydantic_serializer__", "__pydantic_fields_set__"}

            def read(obj: Any, name: str) -> Any:
                if self.active and name in inspected:
                    caller = sys._getframe(1)
                    copying = (
                        caller.f_code is bind_action.__code__
                        and caller.f_locals.get("concrete") is obj
                    )
                    if caller.f_code not in plumbing and not copying and self.project_caller():
                        self.observed_display.update({name} if name in fields else fields)
                return object.__getattribute__(obj, name)

            return read

        for cls, fields in DISPLAY.items():
            cls.__getattribute__ = watch(fields)  # ty: ignore[invalid-assignment]
        builder = getattr(dataclasses, "_FuncBuilder", None)
        generate = builder.add_fns_to_class if builder else dataclasses._create_fn  # ty: ignore[missing-attribute]
        self.generators = {generate.__code__, namedtuple.__code__}
        constructors = {cls: constructor(cls) for cls in metadata}
        constructor_codes = {code for _, methods in constructors.values() for _, code in methods}
        self.runtime = runtime_bindings()

        sys.addaudithook(self.audit)

        def observe(method: Callable) -> Callable:
            def read(*args: Any, **kwargs: Any) -> Any:
                if self.active and self.project_caller():
                    self.reasons.add("Environment variable read during loading or checking")
                return method(*args, **kwargs)

            return read

        for name in ("__getitem__", "__iter__", "__len__"):
            setattr(os._Environ, name, observe(getattr(os._Environ, name)))

    def register_code(self, code: CodeType) -> None:
        # Raw attribute hooks can bypass or temporarily replace field observation.
        if {"__dict__", "__getattribute__"}.intersection(code.co_names + code.co_consts):
            self.observed_display.update(*DISPLAY.values())
        self.codes.add(code)
        sys.monitoring.set_local_events(4, code, sys.monitoring.events.CALL)
        for child in code.co_consts:
            if isinstance(child, CodeType):
                self.register_code(child)

    def project_caller(self, codes: Set[CodeType] | None = None) -> bool:
        frame = sys._getframe(1)
        while frame:
            if frame.f_code in (codes if codes is not None else self.codes):
                return True
            frame = frame.f_back
        return False

    def audit(self, event: str, args: tuple) -> None:
        if not self.active:
            return
        if event == "open":
            if not isinstance(args[0], (str, bytes)):
                if self.project_caller():
                    self.reasons.add("Cannot identify an opened file descriptor")
                return
            file = Path(os.path.abspath(os.fsdecode(args[0])))
            resolved = file.resolve()
            if runtime_path(resolved):
                return
            direct = self.project_caller()
            if not resolved.is_relative_to(self.root):
                if direct:
                    self.reasons.add(f"File outside project: {file}")
                return
            name = str(resolved.relative_to(self.root))
            if resolved != file and direct:
                self.reasons.add(f"Unverified file alias: {file}")
            if direct:
                self.direct_reads.add(name)
            if args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                if direct:
                    self.reasons.add(f"Project file written during review: {name}")
                return
            self.active = False
            try:
                digest = file_digest(resolved)
                if digest is None and resolved.exists():
                    self.reasons.add(f"Cannot verify read file: {name}")
                if name in self.reads and self.reads[name] != digest:
                    self.reasons.add(f"File changed during review: {name}")
                self.reads[name] = digest
            finally:
                self.active = True
        elif event.startswith(
            ("subprocess.", "ctypes.", "_thread.", "sqlite3.", "socket.", "mmap.")
        ) or event in ("os.system", "os.posix_spawn", "os.fork"):
            if self.project_caller():
                detail = args[0] if event == "sqlite3.connect" else event
                self.reasons.add(f"Cannot track all file reads ({detail})")
        elif event.startswith(("os.", "sys.set")) and self.project_caller():
            if event == "os.listdir" and sys._getframe(1).f_globals.get("__name__", "").startswith(
                "importlib."
            ):
                return  # Import discovery is covered by the verified module origins.
            self.reasons.add(f"Unverified external input or side effect ({event})")
        elif event == "exec":
            code = args[0]
            if code in self.codes or sys._getframe(1).f_code in self.generators:
                return
            filename = Path(code.co_filename)
            if (filename.is_absolute() and not runtime_path(filename.resolve())) or (
                not filename.is_absolute() and self.project_caller()
            ):
                self.reasons.add(f"Unverified executed code: {code.co_filename}")

    def finish(
        self, snapshot: dict, prepared: PreparedModel, other_reads: Set[str] = frozenset()
    ) -> None:
        snapshot.update(describe_sources(prepared, self.root, self))
        modules = set(snapshot["syntax"])
        reads = (self.reads.keys() - modules) | self.direct_reads | other_reads
        reads |= modules - snapshot["loading_sources"]
        snapshot["reads"] = {name: file_digest(self.root / name) for name in reads}
        for name in reads & self.reads.keys():
            if snapshot["reads"][name] != self.reads[name]:
                self.reasons.add(f"File changed during review: {name}")
        current = runtime_bindings()
        for namespace, old in self.runtime.items():
            for member, _ in old.items() ^ current.get(namespace, {}).items():
                self.reasons.add(f"Runtime binding changed: {namespace}.{member}")
        snapshot["source_reasons"].extend(sorted(self.reasons))


def runtime_bindings() -> dict:
    def functions(namespace: Mapping) -> dict:
        return {
            name: (id(obj), id(getattr(getattr(obj, "__func__", obj), "__code__", None)))
            for name, obj in namespace.items()
            if isinstance(obj, (FunctionType, type, classmethod, staticmethod))
        }

    bindings = {}
    for name, module in list(sys.modules.items()):
        if module is not None and (name == "analint" or name.startswith("analint.")):
            bindings[name] = functions(vars(module))
            for attr, obj in vars(module).items():
                if isinstance(obj, type) and obj.__module__ == name:
                    bindings[f"{name}.{attr}"] = functions(vars(obj))
    return bindings


def file_digest(path: Path) -> str | None:
    try:
        if path.is_file() and path.resolve() == path:
            return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        pass
    return None


def describe_sources(prepared: PreparedModel, root: Path, observation: Observation) -> dict:
    modules = project_modules(root)
    syntax, reasons = sources(root, modules, _LOADED_SOURCES, _CALLS, observation.observed_display)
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
    return {"syntax": syntax, "source_reasons": reasons}


def describe_prepared(prepared: PreparedModel, root: Path, entry: Path) -> dict:
    from analint.reporter.base import Code
    from analint.review_snapshot import Snapshot
    from analint.validator.engine import _unloaded_file_warnings

    if prepared.load_errors or prepared.spec is None:
        raise SelectionError(
            "--base: historical model could not load: " + "; ".join(map(str, prepared.load_errors))
        )
    # Use the resolved entry because the ordinary report preserves path spelling.
    warnings = [f for f in prepared.structural_findings if f.code == Code.ORPHAN]
    warnings.extend(_unloaded_file_warnings(entry.parent, prepared.modules))
    return {
        **Snapshot(root).model(prepared.spec),
        "warnings": diagnostic_rows(warnings, root),
        "loading_sources": {str(path.relative_to(root)) for path in _LOADED_SOURCES},
    }


def diagnostic_rows(findings: list, root: Path) -> list[tuple]:
    return sorted(
        {(str(f.code), f.location, f.message.replace(str(root) + os.sep, "")) for f in findings}
    )


def diagnostics(result: ValidationResult, root: Path) -> list[tuple]:
    findings = [*result.structural_findings, *result.exploration_findings]
    for check in (
        *result.scenario_results,
        *result.flow_results,
        *result.query_results,
        *result.invariant_results,
    ):
        findings.extend(check.findings)
    from analint.reporter.base import Code, Severity

    return diagnostic_rows(
        [f for f in findings if f.severity != Severity.INFO and f.code != Code.UNLOADED_FILE], root
    )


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

    from analint.validator.engine import _validate_prepared, prepare_model

    observation = Observation(root)
    get_code = importlib.machinery.SourceFileLoader.get_code

    def recorded_code(self: importlib.machinery.SourceFileLoader, fullname: str) -> CodeType | None:
        source = Path(self.path).absolute()
        if source.is_relative_to(root) and not runtime_path(source.resolve()):
            active = observation.active
            observation.active = False
            try:
                data = source.read_bytes()
                if source in _LOADED_SOURCES and data != _LOADED_SOURCES[source]:
                    observation.reasons.add(
                        f"Source changed during loading: {source.relative_to(root)}"
                    )
                _LOADED_SOURCES[source] = data
                code = self.source_to_code(data, str(source))
                observation.register_code(code)
                return code
            finally:
                observation.active = active
        return get_code(self, fullname)

    importlib.machinery.SourceFileLoader.get_code = recorded_code  # ty: ignore[invalid-assignment]
    sys.path[:0] = payload["paths"]
    if payload["historical"]:
        sys.meta_path[:] = [HistoricalFinder(root, payload.get("project_names", set()))]
        original = payload["original_root"]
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

            result = review_current(payload, observation)
        else:
            observation.active = True
            prepared = prepare_model(payload["entry"])
            observation.active = False
            result = describe_prepared(prepared, root, payload["entry"])
            if payload.get("check_history") and result["records"] == payload["records"]:
                observation.active = True
                try:
                    history = _validate_prepared(prepared, **payload["check_history"])
                    result["diagnostics"] = diagnostics(history, root)
                    if not history.is_successful:
                        observation.reasons.add("Historical validation did not pass")
                except (SelectionError, OSError, ValueError) as exc:
                    observation.reasons.add(f"Historical checks could not complete: {exc}")
                finally:
                    observation.active = False
            observation.finish(result, prepared, set(payload["reads"]))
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


def historical_snapshot(
    root: Path,
    entry: Path,
    commit: str,
    directory: Path,
    end: float,
    after: dict,
    options: dict | None,
) -> dict:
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
    if options:
        options = {**options, "lock_entry": tree / entry, "write_lock": False}
        if (profile := options.get("profile")) and Path(profile).resolve().is_relative_to(root):
            options["profile"] = tree / Path(profile).resolve().relative_to(root)
    try:
        return run_worker(
            worker_dir,
            {
                "root": tree,
                "entry": tree / entry,
                "historical": True,
                "paths": import_paths(root, tree, historical=True),
                "original_root": root,
                "reads": list(after["reads"]),
                "records": after["records"],
                "check_history": options,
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
    from analint.validator.run_budget import RunBudget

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
                root = git_root(entry, max(0, end - monotonic()))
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
            timer = RunBudget(None, None)
            saved = directory / "checkpoint.pickle"
            if saved.is_file():
                timer.result = pickle.loads(saved.read_bytes())
            timer.started = started
            timer.stage = "worker"
            timer.invariants_pending = False
            timer.focus("fresh model process")
            return timer.partial()
