"""
Optional Extra Fetcher: adding an optional extra (`voice-memory`, `graph-ner`) to the
running backend's own environment with `uv sync`, after the owner agrees.

A download module in the sense of `ModelDownloadService` (`_OTHER_DOWNLOADS`), under the
extra's own name: the owner presses Install (`install_optional_extra`), the model download
consent dialog shows what the extra turns on and how much it downloads, and the confirm
(`download_model`) runs `uv sync --frozen --extra <name> --inexact --no-dev` in
`dpc-client/core`, with progress. The packages are importable at once, but the services that
use them were built at start without them: DPC needs a restart to turn the features on, and
the UI says so. It never restarts by itself.

**Where it can run.** Only in a source checkout run with uv: the project directory is the one
this package sits in (`pyproject.toml` naming `dpc-client-core` and `uv.lock` beside it), `uv`
is the binary `uv run` names in `UV` for its children, else the one on `PATH`, and the
environment `uv sync` targets (`UV_PROJECT_ENVIRONMENT`, else `<project>/.venv`) must be the
one this interpreter runs from (`sys.prefix`), or the install would land where the backend
does not look. Anything else is refused with its reason, and the terminal command stays the
way to add the extra.

**Nothing the backend holds is replaced.** `--frozen` installs the lock's pins and never
resolves or writes `uv.lock`, and `--inexact` removes nothing; a package already installed at
another version would still be replaced, and on Windows a loaded `.pyd`/`.dll` cannot be.
So a dry run comes first, and a plan that would uninstall or reinstall any package is refused
(`would_replace`), naming them and asking to stop DPC and run the command in a terminal. An
editable package from this checkout (the project itself, `dpc-protocol`) is exempt: its
install is a `.pth` file and its metadata, nothing a running process locks.

**The size** is the lock's: for every package the dry run would add, the size of the wheel
`uv.lock` lists for this interpreter's tags (the order `packaging.tags.sys_tags()` gives),
and for a wheel the lock lists no size for (the PyTorch index states none), the
`Content-Length` of a HEAD request to the URL in the lock, the host uv downloads it from. One
size not known makes the whole size unknown rather than a figure that leaves out torch.

**Refusals** (`InstallRefused.code`, answered by `install_optional_extra` with the terminal
command): `unknown_extra`, `uv_missing`, `not_this_environment`, `would_replace`, `uv_failed`
(the dry run failed, or said nothing this module recognises), `already_downloading` (another
extra is being installed).

**What it occupies** is the download times `INSTALLED_PER_DOWNLOADED`, an estimate (wheels
are zip files and the lock states only their compressed size); the free-space check counts
both, as for the engines' downloads.

**A cut install is not an install.** A marker file in the environment (`INSTALL_MARKER`) holds
the name of the extra being installed; it is written before uv runs and removed after a good
end. It counts against the extra it names and against an extra that includes that one
(`graph-ner` carries the whole `voice-memory` stack), not against the others: a plan only adds
packages, so a cut `graph-ner` leaves `voice-memory`'s intact. A marker nobody can read counts
against every extra. A dry run that says "Would make no changes" while every import is found
removes the marker that counts against its extra: the packages are whole, and a terminal
repair (which never touches the marker) is recognised the next time Install is pressed. A package counts as found only when its spec has an
`origin`: a folder uv left without its `__init__.py` is a namespace package, found but empty.

**Progress** is uv's own lines. Without a terminal, uv prints `Downloading <name> (<size>)`
and then ` Downloaded <name>` for every large wheel (measured with uv 0.11.26, 2026-12-13);
the bytes of the finished ones are the progress against the size above.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import unquote

logger = logging.getLogger(__name__)

# The subsystem every uv process of this module is registered as (ADR-046 point 3).
LAUNCHER = "uv_sync"

# The dry run reads the lock and the environment: seconds. The install downloads gigabytes;
# the limit only stops a hung uv, long past a slow link (3.5 GB at 2 Mbit/s is about 4 hours).
PLAN_TIMEOUT_S = 120
INSTALL_TIMEOUT_S = 6 * 3600
# A plan the Install press made is reused by the dialog's size read for this long.
PLAN_FRESH_S = 60.0
HEAD_TIMEOUT_S = 15.0
# Installed bytes per downloaded byte. Measured 2026-12-14 on the owner's Windows machine
# (CPython 3.12, torch 2.11.0+cu128): the RECORD sizes of the 35 distributions voice-memory adds
# to a base install, 4.82 GB, over their wheels in uv.lock, 2.89 GB (1.670; graph-ner 1.676).
# Other platforms are not measured, so the figure is shown as an estimate everywhere.
INSTALLED_PER_DOWNLOADED = 1.68
# Written into the environment before uv runs, removed after a good end; holds the extra's name.
INSTALL_MARKER = ".dpc_optional_extra_install_started"

# One install at a time in one environment, whichever extra.
_INSTALL_LOCK = threading.Lock()

# uv's dry-run plan lines: ` + name==version`, ` - name==version`, ` ~ name==version`.
_PLAN_LINE = re.compile(r"^\s*([+\-~])\s+([A-Za-z0-9][A-Za-z0-9._\-]*)==(\S+)")
# uv's lines without a terminal (see the module docstring).
_DOWNLOADING = re.compile(r"^\s*Downloading\s+(\S+)\s+\((\d+(?:\.\d+)?)\s*(B|KiB|MiB|GiB|TiB)\)\s*$")
_DOWNLOADED = re.compile(r"^\s*Downloaded\s+(\S+)\s*$")
_PHASE = re.compile(r"^\s*(Prepared|Installed|Uninstalled|Resolved)\s+\d+\s+packages?\b")
_UNITS = {"B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30, "TiB": 1 << 40}


def normalize(name: str) -> str:
    """A distribution name as PEP 503 compares them."""
    return re.sub(r"[-_.]+", "-", name).lower()


class InstallRefused(RuntimeError):
    """The install cannot run here; `code` says why, `message` in words."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Plan:
    """What `uv sync --dry-run` said it would do; `lines` counts the plan lines it recognised,
    exempt ones included."""

    adds: Tuple[Tuple[str, str], ...]
    replaces: Tuple[str, ...]
    lines: int = field(default=0, compare=False)


def parse_plan(text: str, exempt: Sequence[str] = ()) -> Plan:
    """The dry run's plan: the packages it would add, and the names it would uninstall or
    reinstall (a replacement is both a `-` and a `+`). Names in `exempt` (editable packages of
    this checkout) are neither."""
    skip = {normalize(n) for n in exempt}
    plus: List[Tuple[str, str]] = []
    gone: List[str] = []
    seen = 0
    for line in text.splitlines():
        found = _PLAN_LINE.match(line)
        if not found:
            continue
        seen += 1
        sign, name, version = found.groups()
        if normalize(name) in skip:
            continue
        if sign == "+":
            plus.append((name, version))
        elif name not in gone:
            gone.append(name)
    removed = {normalize(n) for n in gone}
    return Plan(adds=tuple(p for p in plus if normalize(p[0]) not in removed), replaces=tuple(gone), lines=seen)


# What uv prints for a plan with nothing to do (uv 0.11.26).
NOTHING_TO_DO = "Would make no changes"


def package_missing(name: str) -> bool:
    """Whether the package `name` cannot be imported from what is on disk, asked without importing
    it (torch does not load): no spec, or a spec without an `origin`, which is a namespace package,
    a folder with no `__init__.py` in it. Every reader of an extra's packages asks this."""
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return True
    return spec is None or not getattr(spec, "origin", None)


# -- where it can run ------------------------------------------------------------------------


def find_uv(environ: Optional[Mapping[str, str]] = None,
            which: Callable[[str], Optional[str]] = shutil.which) -> Optional[str]:
    """The uv binary: the one `uv run` names in `UV` for its children, else `uv` on PATH."""
    env = os.environ if environ is None else environ
    named = env.get("UV")
    if named and Path(named).is_file():
        return named
    return which("uv")


def project_dir() -> Path:
    """`dpc-client/core`: the directory this package sits in (never the working directory)."""
    return Path(__file__).resolve().parents[2]


def _is_checkout(project: Path) -> bool:
    try:
        text = (project / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return False
    return (project / "uv.lock").is_file() and re.search(r'^name\s*=\s*"dpc-client-core"', text, re.M) is not None


def project_environment(project: Path, environ: Optional[Mapping[str, str]] = None) -> Path:
    """The environment `uv sync` targets: `UV_PROJECT_ENVIRONMENT` (relative to the project),
    else `<project>/.venv`."""
    env = os.environ if environ is None else environ
    raw = env.get("UV_PROJECT_ENVIRONMENT")
    target = Path(raw) if raw else project / ".venv"
    return target if target.is_absolute() else project / target


def _same_path(a: Path, b: Path) -> bool:
    def key(p: Path) -> str:
        try:
            return os.path.normcase(str(Path(p).resolve()))
        except OSError:
            return os.path.normcase(os.path.abspath(str(p)))
    return key(a) == key(b)


@dataclass(frozen=True)
class Place:
    """Where an install runs: the uv binary, the project directory, its environment."""

    uv: str
    project: Path
    environment: Path


def where_to_install(command: str, *, environ: Optional[Mapping[str, str]] = None,
                     which: Callable[[str], Optional[str]] = shutil.which,
                     project: Optional[Path] = None, prefix: Optional[str] = None) -> Place:
    """The place an install runs, or `InstallRefused` naming why there is none here."""
    project = project_dir() if project is None else project
    if not _is_checkout(project):
        raise InstallRefused(
            "not_this_environment",
            f"DPC is not running from a source checkout with uv.lock ({project}), so it cannot add "
            f"the extra itself; in the DPC source folder dpc-client/core run: {command}")
    uv = find_uv(environ, which)
    if not uv:
        raise InstallRefused(
            "uv_missing",
            f"uv is not found (neither UV nor PATH names it), so DPC cannot add the extra itself; "
            f"install uv, then from dpc-client/core run: {command}")
    environment = project_environment(project, environ)
    running = Path(sys.prefix if prefix is None else prefix)
    if not _same_path(environment, running):
        raise InstallRefused(
            "not_this_environment",
            f"DPC runs from {running}, not from the environment uv syncs ({environment}); an install "
            f"there would not reach this backend. From dpc-client/core run: {command}")
    return Place(uv=uv, project=project, environment=environment)


# -- the lock ----------------------------------------------------------------------------------


def read_lock(project: Path) -> List[Dict[str, Any]]:
    """`uv.lock`'s packages."""
    import tomllib

    with (project / "uv.lock").open("rb") as handle:
        return list(tomllib.load(handle).get("package") or [])


def editable_names(packages: Sequence[Dict[str, Any]]) -> List[str]:
    """The packages of this checkout installed in place (editable, virtual or a directory)."""
    local = ("editable", "virtual", "directory")
    return [p["name"] for p in packages if isinstance(p.get("source"), dict) and any(k in p["source"] for k in local)]


def _tag_ranks() -> Optional[Dict[str, int]]:
    """This interpreter's wheel tags, best first, as rank by tag; None without `packaging`."""
    try:
        from packaging.tags import sys_tags
    except ImportError:
        return None
    return {str(tag): i for i, tag in enumerate(sys_tags())}


def _wheel_rank(url: str, ranks: Dict[str, int]) -> Optional[int]:
    try:
        from packaging.utils import parse_wheel_filename

        _name, _version, _build, tags = parse_wheel_filename(unquote(url.rsplit("/", 1)[-1]))
    except Exception:
        return None
    found = [ranks[str(t)] for t in tags if str(t) in ranks]
    return min(found) if found else None


def _open(request: Any, timeout: float) -> Any:
    """`music_model_fetcher.urlopen`: a request moves on from an address that does not answer. Imported
    here because that module imports the engine pin fetcher, which this package loads first. Tests patch this seam."""
    from .music_model_fetcher import urlopen

    return urlopen(request, timeout)


def head_bytes(url: str) -> Optional[int]:
    """The `Content-Length` of a HEAD request to `url`, following redirects; None when unknown."""
    import urllib.request

    try:
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "dpc-client"})
        with _open(request, HEAD_TIMEOUT_S) as answer:  # noqa: S310 (the lock's URL)
            length = answer.headers.get("Content-Length")
        return int(length) if length else None
    except Exception as exc:
        logger.info("No size for %s: %s", url, exc)
        return None


def package_bytes(package: Dict[str, Any], ranks: Dict[str, int],
                  head: Optional[Callable[[str], Optional[int]]] = None) -> Optional[int]:
    """The download of one locked package here: its best wheel for these tags (the lock's size,
    else a HEAD request), else its sdist; None when nothing says."""
    best: Optional[Tuple[int, Dict[str, Any]]] = None
    for wheel in package.get("wheels") or []:
        url = wheel.get("url") or ""
        rank = _wheel_rank(url, ranks)
        if rank is not None and (best is None or rank < best[0]):
            best = (rank, wheel)
    chosen = best[1] if best is not None else package.get("sdist")
    if not isinstance(chosen, dict):
        return None
    size = chosen.get("size")
    if isinstance(size, int):
        return size
    url = chosen.get("url")
    return (head or head_bytes)(url) if url else None


def download_bytes(adds: Sequence[Tuple[str, str]], packages: Sequence[Dict[str, Any]],
                   ranks: Optional[Dict[str, int]],
                   head: Optional[Callable[[str], Optional[int]]] = None) -> Optional[int]:
    """The bytes the plan's additions download; None when any one is not known."""
    if ranks is None:
        return None
    by_key = {(normalize(p.get("name", "")), str(p.get("version", ""))): p for p in packages}
    total = 0
    for name, version in adds:
        package = by_key.get((normalize(name), version))
        size = package_bytes(package, ranks, head) if package is not None else None
        if size is None:
            logger.info("The size of %s %s is not known; the extra's size is shown as unknown", name, version)
            return None
        total += size
    return total


# -- the runs ------------------------------------------------------------------------------------


def _run_supervised(*args: Any, **kwargs: Any) -> Any:
    from ..dpc_agent.tools import process as _process

    return _process.run_supervised(*args, **kwargs)


def _failure_reason(stdout: str, stderr: str) -> str:
    """uv's own words for why it stopped: its `error:` line and what follows, else the tail."""
    lines = [ln.rstrip() for ln in f"{stderr or ''}\n{stdout or ''}".splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        if line.lstrip().lower().startswith("error"):
            return " | ".join(ln.strip() for ln in lines[i:i + 4])[:600]
    return " | ".join(ln.strip() for ln in lines[-3:])[-600:] or "no message"


class _Tracker:
    """uv's lines as progress: the bytes of every wheel it said it finished downloading, against
    the planned size (or the sum it announced, when that is larger), so the bar only grows."""

    def __init__(self, expected: Optional[int], report: Optional[Callable[[int, Optional[int]], None]]):
        self._lock = threading.Lock()
        self._announced: Dict[str, int] = {}
        self._finished: set = set()
        self._expected = expected
        self._report = report

    def _done(self) -> int:
        return sum(self._announced.get(name, 0) for name in self._finished)

    def _whole(self) -> Optional[int]:
        if self._expected is None:
            return None
        return max(self._expected, sum(self._announced.values()))

    def feed(self, line: str) -> None:
        text = line.strip()
        start = _DOWNLOADING.match(text)
        if start:
            with self._lock:
                self._announced[start[1]] = int(float(start[2]) * _UNITS[start[3]])
            return
        end = _DOWNLOADED.match(text)
        if end:
            with self._lock:
                self._finished.add(end[1])
                done, whole = self._done(), self._whole()
            if self._report:
                self._report(done, whole)
            return
        if _PHASE.match(text):
            logger.info("uv: %s", text)

    def finished(self) -> None:
        """uv ended well: the bar is full."""
        with self._lock:
            whole = self._whole()
            done = whole if whole is not None else self._done()
        if self._report and done:
            self._report(done, done)


# -- one extra -----------------------------------------------------------------------------------


class OptionalExtra:
    """One optional extra as a download module (`DOWNLOAD_NAME`, `PURPOSE`,
    `CONSEQUENCE_IF_DECLINED`, `is_present`, `size_bytes`, `location`, `download`)."""

    def __init__(self, *, name: str, purpose: str, consequence: str, imports: Sequence[str],
                 includes: Sequence[str] = ()):
        self.EXTRA = name
        # The extras whose packages this one installs too: a cut install of any of them is a cut
        # install of this one.
        self.INCLUDES: Tuple[str, ...] = tuple(includes)
        self.DOWNLOAD_NAME = name
        self.PURPOSE = purpose
        self.CONSEQUENCE_IF_DECLINED = consequence
        self.IMPORTS: Tuple[str, ...] = tuple(imports)
        # What a person types to add it by hand, from dpc-client/core. The app's own command
        # (`uv_args`) adds `--frozen --no-dev`: the lock's pins and no dev group.
        self.COMMAND = f"uv sync --extra {name} --inexact"
        self._plan: Optional[Tuple[float, Plan, Optional[int]]] = None
        self._clock = time.monotonic

    def __repr__(self) -> str:
        return f"<OptionalExtra {self.EXTRA}>"

    # -- the reads ---------------------------------------------------------------------------

    def missing_imports(self) -> List[str]:
        """The packages the extra's features import that cannot be found (none are imported). A
        spec without an `origin` is a namespace package: a folder with no `__init__.py` in it."""
        importlib.invalidate_caches()
        return [name for name in self.IMPORTS if package_missing(name)]

    def marker_path(self) -> Path:
        return Path(self.location()) / INSTALL_MARKER

    def unfinished_install(self) -> Optional[str]:
        """The extra whose install was started here and did not end well, when that counts against
        this one (it is this extra, or one this extra includes, or the marker names none); else None."""
        try:
            named = self.marker_path().read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        except OSError:
            return "an optional extra"
        if not named:
            return "an optional extra"
        if named == self.EXTRA or named in self.INCLUDES or named not in EXTRAS:
            return named
        return None

    def _clear_stale_marker(self) -> None:
        """Remove the marker that counts against this extra, once the dry run found nothing to do and
        every import is found: the install is whole (it ended, or a terminal command finished it)."""
        if self.unfinished_install() is None or self.missing_imports():
            return
        try:
            self.marker_path().unlink(missing_ok=True)
            logger.info("The %s extra is whole; its stale install marker is removed", self.EXTRA)
        except OSError as exc:
            logger.warning("Could not remove the stale install marker %s: %s", self.marker_path(), exc)

    def is_present(self) -> bool:
        return self.unfinished_install() is None and not self.missing_imports()

    def location(self) -> str:
        """The environment the packages go into: this interpreter's."""
        return sys.prefix

    def uv_args(self, uv: str, *, dry_run: bool) -> List[str]:
        """The uv command the app runs: the lock's pins (`--frozen`), nothing removed (`--inexact`),
        not the dev group."""
        args = [uv, "sync", "--frozen", "--extra", self.EXTRA, "--inexact", "--no-dev", "--color", "never"]
        return args + ["--dry-run"] if dry_run else args

    # -- the plan ----------------------------------------------------------------------------

    def plan(self, place: Optional[Place] = None, runner: Optional[Callable[..., Any]] = None) -> Plan:
        """The dry run; `InstallRefused` when it fails or would replace anything."""
        place = place or where_to_install(self.COMMAND)
        runner = runner or _run_supervised
        try:
            exempt = editable_names(read_lock(place.project))
        except Exception as exc:
            raise InstallRefused("uv_failed", f"uv.lock could not be read ({exc}); from dpc-client/core run: "
                                              f"{self.COMMAND}") from exc
        run = runner(self.uv_args(place.uv, dry_run=True), launcher=LAUNCHER, launcher_kind="subsystem",
                     timeout=PLAN_TIMEOUT_S, cwd=str(place.project))
        if run.timed_out or run.returncode != 0:
            raise InstallRefused(
                "uv_failed",
                f"uv could not plan the {self.EXTRA} install (exit {run.returncode}): "
                f"{_failure_reason(run.stdout, run.stderr)}")
        said = f"{run.stderr or ''}\n{run.stdout or ''}"
        found = parse_plan(said, exempt)
        if not found.lines and NOTHING_TO_DO not in said:
            # A uv whose lines this module does not read would pass the replace guard empty.
            raise InstallRefused(
                "uv_failed",
                f"uv's plan for {self.EXTRA} was not in a form DPC reads ({_failure_reason(said, '')}); "
                f"from dpc-client/core run: {self.COMMAND}")
        if NOTHING_TO_DO in said and not found.adds and not found.replaces:
            self._clear_stale_marker()
        if found.replaces:
            names = ", ".join(found.replaces[:8]) + (" and more" if len(found.replaces) > 8 else "")
            raise InstallRefused(
                "would_replace",
                f"adding {self.EXTRA} would replace {len(found.replaces)} installed package(s) ({names}), which "
                f"the running DPC may hold open; stop DPC, then from dpc-client/core run: {self.COMMAND}")
        return found

    def check(self, runner: Optional[Callable[..., Any]] = None) -> Plan:
        """Everything the Install press refuses before the dialog: the place and the plan. The
        plan is kept for the dialog's size read."""
        found = self.plan(runner=runner)
        self._plan = (self._clock(), found, None)
        return found

    def size_bytes(self) -> Optional[int]:
        """The bytes the install downloads (the module docstring says how); None when unknown."""
        kept = self._plan
        found = kept[1] if kept is not None and self._clock() - kept[0] < PLAN_FRESH_S else None
        try:
            place = where_to_install(self.COMMAND)
            if found is None:
                found = self.plan(place)
            size = download_bytes(found.adds, read_lock(place.project), _tag_ranks())
        except InstallRefused as refused:
            logger.info("The %s size is not known: %s", self.EXTRA, refused.message)
            return None
        self._plan = (self._clock(), found, size)
        return size

    def installed_bytes(self) -> Optional[int]:
        """What the install occupies, estimated from the planned download; None when unknown."""
        kept = self._plan
        if kept is None or kept[2] is None or self._clock() - kept[0] >= PLAN_FRESH_S:
            return None
        return int(kept[2] * INSTALLED_PER_DOWNLOADED)

    # -- the install -------------------------------------------------------------------------

    def download(self, on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
                 runner: Optional[Callable[..., Any]] = None) -> None:
        """Plan again, then run uv; blocking, run it in a thread. RuntimeError names why it did not
        install (`InstallRefused` for a refusal before uv ran)."""
        if not _INSTALL_LOCK.acquire(blocking=False):
            raise InstallRefused("already_downloading", "another optional extra is being installed; wait for it")
        runner = runner or _run_supervised
        try:
            place = where_to_install(self.COMMAND)
            self.plan(place, runner)  # what was planned at the press may have changed since
            kept = self._plan
            tracker = _Tracker(kept[2] if kept is not None else None, on_progress)
            logger.info("Installing the %s extra into %s with %s", self.EXTRA, place.environment, place.uv)
            try:
                self.marker_path().write_text(self.EXTRA, encoding="utf-8")
            except OSError as exc:
                raise RuntimeError(f"could not write {self.marker_path()} ({exc}); from dpc-client/core run: "
                                   f"{self.COMMAND}") from exc
            # ceiling_mb=0: no memory ceiling, as for a Strata model's install: the owner agreed to
            # the whole install, and a kill half-way leaves an environment half installed.
            run = runner(self.uv_args(place.uv, dry_run=False), launcher=LAUNCHER, launcher_kind="subsystem",
                         timeout=INSTALL_TIMEOUT_S, cwd=str(place.project), ceiling_mb=0,
                         on_stdout=tracker.feed, on_stderr=tracker.feed)
            if run.timed_out:
                raise RuntimeError(
                    f"uv ran past {INSTALL_TIMEOUT_S // 3600} hours and was stopped ({run.killed}); "
                    "install again from here")
            if run.returncode != 0:
                raise RuntimeError(
                    f"uv did not install {self.EXTRA} (exit {run.returncode}): {_failure_reason(run.stdout, run.stderr)}; "
                    "install again from here")
            missing = self.missing_imports()
            if missing:
                raise RuntimeError(f"uv ended well but {', '.join(missing)} still cannot be found in "
                                   f"{place.environment}; install again from here")
            self.marker_path().unlink(missing_ok=True)
            tracker.finished()
            logger.info("The %s extra is installed; DPC turns its features on at the next start", self.EXTRA)
        finally:
            _INSTALL_LOCK.release()


# What the extra's readers import: memory search (dpc_agent/memory.py, faiss_index.py) takes sentence_transformers,
# transformers, torch and faiss; local Whisper (providers/whisper_provider.py) runs on audio.cpp and takes only
# soundfile, for an audio's length where ffprobe does not read it. sentencepiece rides along in the extra but nothing
# here imports it by name.
VOICE_MEMORY_IMPORTS = ("torch", "transformers", "sentence_transformers", "faiss", "soundfile")

VOICE_MEMORY = OptionalExtra(
    name="voice-memory",
    purpose=("Agent memory search (bge-m3): the voice-memory extra, torch with CUDA where it has it, transformers, "
             "sentence-transformers and faiss, installed into DPC's own Python environment with uv. Voice messages "
             "do not need it: local Whisper runs on audio.cpp"),
    consequence="Memory search by meaning stays off; DPC keeps working without it.",
    imports=VOICE_MEMORY_IMPORTS,
)

GRAPH_NER = OptionalExtra(
    name="graph-ner",
    purpose=("Knowledge Graph entity extraction during Sleep (GLiNER): the graph-ner extra, GLiNER with the "
             "voice-memory stack it runs on, installed into DPC's own Python environment with uv"),
    consequence="Automatic entity extraction during Sleep stays skipped; DPC keeps working without it.",
    imports=("gliner",) + VOICE_MEMORY_IMPORTS,
    includes=("voice-memory",),
)

# The allow-list: no other name ever reaches uv.
EXTRAS: Dict[str, OptionalExtra] = {extra.EXTRA: extra for extra in (VOICE_MEMORY, GRAPH_NER)}


def for_name(name: Any) -> OptionalExtra:
    """The extra called `name`; `InstallRefused` (`unknown_extra`) for anything else."""
    extra = EXTRAS.get(name) if isinstance(name, str) else None
    if extra is None:
        raise InstallRefused("unknown_extra", f"{name!r} is not an optional extra DPC installs "
                                              f"({', '.join(EXTRAS)})")
    return extra
