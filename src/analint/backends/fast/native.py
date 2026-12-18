"""Build and load the bundled BDD core on demand."""

from __future__ import annotations

import ctypes as C
import hashlib
import os
import platform
import shlex
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from functools import cache
from pathlib import Path
from time import monotonic
from typing import Any, TypeVar

from analint.validator.run_budget import bounded_deadline

Ref = C.c_uint32
Byte = C.c_uint8
TIME_LIMIT = 4.0
T = TypeVar("T")


class Unsupported(Exception):
    """The native backend cannot safely decide this check."""


class NativeUnavailable(Unsupported):
    """The optional C core could not be loaded."""


class ReplayError(Unsupported):
    """A symbolic certificate disagreed with the stock kernel."""


class LimitReached(Unsupported):
    """The arena cannot be reused after a native operation ran out of resources."""


class RouteDeadline(LimitReached):
    """The check ran out of its per-route time budget."""


class Event(C.Structure):
    _fields_ = [("relation", Ref), ("writes", C.POINTER(Byte)), ("top", Ref), ("width", Ref)]


def _private_directory(directory: Path) -> Path:
    requested = directory.absolute()
    directory = requested.parent.resolve() / requested.name
    uid = os.getuid()
    for parent in reversed(directory.parents):
        try:
            metadata = parent.lstat()
        except FileNotFoundError:
            parent.mkdir(mode=0o700, exist_ok=True)
            metadata = parent.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid not in (0, uid)
            or (metadata.st_mode & 0o022 and not metadata.st_mode & stat.S_ISVTX)
        ):
            raise NativeUnavailable(f"unsafe native cache ancestor: {parent}")
    directory.mkdir(mode=0o700, exist_ok=True)
    metadata = directory.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != uid
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise NativeUnavailable(f"native cache must be an owned mode 0700 directory: {directory}")
    return directory


@cache
def _library(override: str | None, compiler: str) -> C.CDLL:
    if sys.platform not in {"darwin", "linux"}:
        raise NativeUnavailable(f"unsupported native platform: {sys.platform}")
    source = Path(__file__).with_name("bdd.c")
    try:
        identity = f"{sys.platform}/{platform.machine()}/c11-v2".encode()
        digest = hashlib.sha256(source.read_bytes() + identity).hexdigest()
        name = f"bdd-{digest}.so"
        if override is not None:
            return _load_from_cache(Path(override).expanduser(), name, source, compiler)
        try:
            return _load_from_cache(Path.home() / ".cache" / "analint-fast", name, source, compiler)
        except OSError:
            directory = Path(tempfile.gettempdir()) / f"analint-fast-{os.getuid()}"
            return _load_from_cache(directory, name, source, compiler)
    except (OSError, AttributeError, RuntimeError, ValueError) as exc:
        raise NativeUnavailable(f"could not build or load the native BDD core: {exc}") from exc


def _load_from_cache(directory: Path, name: str, source: Path, compiler: str) -> C.CDLL:
    directory = _private_directory(directory)
    library = directory / name
    try:
        return _open_library(library)
    except (OSError, AttributeError):
        pass

    with tempfile.TemporaryDirectory(dir=directory) as build:
        temporary = Path(build) / name
        shared = ["-dynamiclib"] if sys.platform == "darwin" else ["-shared", "-fPIC"]
        try:
            subprocess.run(
                [
                    *shlex.split(compiler),
                    "-std=c11",
                    "-O3",
                    *shared,
                    "-D_POSIX_C_SOURCE=200809L",
                    str(source),
                    "-o",
                    str(temporary),
                ],
                check=True,
                capture_output=True,
                timeout=15,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            diagnostic = (exc.stderr or b"").decode(errors="replace").strip().splitlines()[:1]
            if isinstance(exc, subprocess.CalledProcessError):
                reason = f"compiler exited with status {exc.returncode}"
            else:
                reason = f"compiler timed out after {exc.timeout} seconds"
            detail = ": ".join([reason, *diagnostic])
            raise NativeUnavailable(f"could not compile the native BDD core: {detail}") from exc
        except OSError as exc:
            raise NativeUnavailable(f"could not run the C compiler: {exc}") from exc
        temporary.chmod(0o500)
        lib = _open_library(temporary)
        os.replace(temporary, library)
        return lib


def _open_library(library: Path) -> C.CDLL:
    metadata = library.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or (metadata.st_mode & 0o077)
    ):
        raise NativeUnavailable(f"unsafe native library: {library}")
    lib = C.CDLL(str(library))
    signatures = {
        "init": (C.c_void_p, Ref, Ref, C.c_double),
        "free": (None, C.c_void_p),
        "memory": (C.c_size_t, C.c_void_p),
        "use": (None, C.c_void_p, C.c_double),
        "exhausted": (C.c_int, C.c_int),
        "var": (Ref, Ref),
        "ite": (Ref, Ref, Ref, Ref),
        "and": (Ref, Ref, Ref),
        "intersects": (C.c_int, Ref, Ref),
        "import": (None, C.c_void_p, C.POINTER(Ref), Ref, C.POINTER(Ref), Ref),
        "cardinality": (C.c_double, Ref),
        "decompose": (None, Ref, C.POINTER(Ref), Ref),
        "support": (None, Ref, C.POINTER(Byte), Ref),
        "project": (Ref, Ref, C.POINTER(Byte), Ref),
        "close": (Ref, Ref, Ref, C.POINTER(Event), Ref, C.c_int),
        "image": (Ref, Ref, C.POINTER(Event), Ref, Ref, Ref, C.c_int),
        "clear": (None,),
        "pick": (C.c_int, Ref, C.POINTER(Byte), Ref),
    }
    for name, (result, *args) in signatures.items():
        function = getattr(lib, f"bdd_{name}")
        function.restype = result
        function.argtypes = args
    return lib


def load() -> C.CDLL:
    return _library(os.getenv("ANALINT_FAST_CACHE_DIR"), os.getenv("CC", "cc"))


class BDD:
    def __init__(
        self,
        library: C.CDLL,
        bits: int,
        *,
        deadline: float | None = None,
        started: float | None = None,
        wide: bool = False,
    ) -> None:
        self.lib = library
        self.bits = bits
        self.seconds = 10.0 if wide else TIME_LIMIT
        self.handle = None
        seconds = self._time_budget(deadline, started)
        nodes = 12_000_000 if wide else 65_536 if bits < 18 else 5_000_000
        self.handle = library.bdd_init(bits, nodes, seconds)
        if not self.handle:
            raise Unsupported("could not allocate a BDD arena")
        self.image_events = None

    def __del__(self) -> None:
        if self.handle:
            self.lib.bdd_free(self.handle)

    def activate(self, deadline: float | None = None) -> None:
        self.lib.bdd_use(self.handle, self._time_budget(deadline))
        self.ensure()

    def _time_budget(self, deadline: float | None, started: float | None = None) -> float:
        deadline = bounded_deadline(deadline)
        now = monotonic()
        arena_deadline = (now if started is None else started) + self.seconds
        self.route_limited = deadline is not None and deadline < arena_deadline
        end = deadline if self.route_limited and deadline is not None else arena_deadline
        seconds = end - now
        if seconds <= 0:
            if self.route_limited:
                raise RouteDeadline("BDD check deadline reached")
            raise LimitReached("native BDD time limit reached before allocating an arena")
        return min(seconds, self.seconds)

    def memory(self) -> int:
        return self.lib.bdd_memory(self.handle)

    def ensure(self, operation: str | None = None, *, poll_deadline: bool = True) -> None:
        exhausted = self.lib.bdd_exhausted(poll_deadline)
        detail = f" during {operation}" if operation else ""
        if exhausted == 2 and self.route_limited:
            raise RouteDeadline(f"BDD check deadline reached{detail}")
        if exhausted:
            raise LimitReached(f"native BDD node or time limit reached{detail}")

    def checked(self, items: Iterable[T]) -> Iterable[T]:
        for i, item in enumerate(items):
            if i % 256 == 0:
                self.ensure()
            yield item

    def var(self, level: int) -> int:
        return self.lib.bdd_var(level)

    def ite(self, test: int, yes: int, no: int) -> int:
        return self.lib.bdd_ite(test, yes, no)

    def both(self, left: int, right: int) -> int:
        return self.lib.bdd_and(left, right)

    def intersects(self, left: int, right: int) -> bool:
        result = self.lib.bdd_intersects(left, right)
        self.ensure(poll_deadline=False)
        return bool(result)

    def import_refs(self, source: BDD, levels: Any, importer: int, refs: list[int]) -> list[int]:
        values = (Ref * len(refs))(*refs)
        self.lib.bdd_import(source.handle, levels, importer, values, len(values))
        self.ensure("circuit import")
        return list(values)

    def level_map(self, levels: dict[int, int]) -> Any:
        return (Ref * self.bits)(*(levels.get(bit, 0xFFFFFFFF) for bit in range(self.bits)))

    def either(self, left: int, right: int) -> int:
        return self.both(left ^ 1, right ^ 1) ^ 1

    def all(self, refs: Iterable[int]) -> int:
        result = 1
        for ref in self.checked(refs):
            result = self.both(result, ref)
        return result

    def any(self, refs: Iterable[int]) -> int:
        result = 0
        for ref in self.checked(refs):
            result = self.either(result, ref)
        return result

    def cube(self, variables: tuple[int, ...], code: int) -> int:
        return self.all(
            bit ^ (1 - (code >> i & 1)) for i, bit in reversed(tuple(enumerate(variables)))
        )

    def support(self, *refs: int) -> set[int]:
        mask = (Byte * self.bits)()
        for ref in refs:
            if ref > 1:
                self.lib.bdd_support(ref, mask, len(mask))
        self.ensure()
        return {i for i, used in enumerate(mask) if used}

    def events(self, relations: list[tuple[int, set[int]]]) -> Any:
        events = []
        for relation, writes in relations:
            if not relation or not writes:
                continue
            mask = (Byte * self.bits)(*(i in writes for i in range(self.bits)))
            events.append(Event(relation, mask, min(self.support(relation) | writes), len(mask)))
        return (Event * len(events))(*sorted(events, key=lambda event: event.top))

    def close(self, seed: int, allowed: int, events: Any, *, backward: bool = False) -> int:
        result = self.lib.bdd_close(seed, allowed, events, len(events), int(backward))
        self.image_events = None
        self.ensure()
        return result

    def image(
        self, seed: int, events: Any, *, backward: bool = False, index: int | None = None
    ) -> int:
        if self.image_events is not events:
            self.lib.bdd_clear()
            self.image_events = events
        first, end = (0, len(events)) if index is None else (index, index + 1)
        result = self.lib.bdd_image(seed, events, len(events), first, end, int(backward))
        self.ensure("witness layer expansion" if index is None else "witness path reconstruction")
        return result

    def project(self, states: int, keep: set[int]) -> int:
        mask = (Byte * self.bits)(*(i not in keep for i in range(self.bits)))
        self.image_events = None
        result = self.lib.bdd_project(states, mask, len(mask))
        self.ensure()
        return result

    def pick(self, states: int) -> tuple[int, ...]:
        bits = (Byte * self.bits)()
        success = self.lib.bdd_pick(states, bits, len(bits))
        self.ensure("witness state selection")
        if not success:
            raise ReplayError("could not select a state from the witness set")
        return tuple(bits)

    def cardinality(self, states: int) -> int:
        count = self.lib.bdd_cardinality(states)
        self.ensure()
        if count < 2**53:
            return int(count)
        # Recount large sets exactly using the same reduced diagram.
        known = {0: (self.bits, 0), 1: (self.bits, 1)}
        pending = [(states, None)]
        record = (Ref * 3)()
        steps = 0
        while pending:
            if steps % 256 == 0:
                self.ensure()
            steps += 1
            ref, node = pending.pop()
            if ref in known:
                continue
            if node is None:
                self.lib.bdd_decompose(ref, record, len(record))
                level, low, high = record
                pending.extend(((ref, (level, low, high)), (low, None), (high, None)))
            else:
                level, low, high = node
                known[ref] = (
                    level,
                    sum(known[child][1] << (known[child][0] - level - 1) for child in (low, high)),
                )
        self.ensure()
        level, total = known[states]
        return total << level
