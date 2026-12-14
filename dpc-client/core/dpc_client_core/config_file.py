"""The one reader and writer of config.ini's bytes.

Settings, the shell's memory ceiling, the CLI and run_service's HF block each
used to open the file their own way (locale encoding, UTF-8, interpolation on
or off), so a value holding a '%' read differently depending on who read it.
Everything here is neutral: this module imports nothing from dpc_client_core
at import time, so the earliest reader (run_service, before huggingface loads)
can use it too.
"""

import codecs
import configparser
import io
import locale
import logging
import os
import threading
import time
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger(__name__)

# How many times os.replace is retried when Windows refuses it because a
# reader holds the file open (same constant as the two other copies below).
_REPLACE_TRIES = 5


def new_parser() -> configparser.ConfigParser:
    """A parser with no interpolation and '#' inline comments.

    With `interpolation=None` a value needs no doubling: ``a%(x)s%b`` is stored
    and read as written, by every reader built on this.
    """
    return configparser.ConfigParser(interpolation=None, inline_comment_prefixes=('#',))


def read_text(path) -> str:
    """The file's text: UTF-8, or the locale's encoding when UTF-8 fails.

    A UTF-8 byte-order mark at the head of the file is dropped. A file that
    decodes in neither raises UnicodeDecodeError to the caller (the caller
    decides what an unreadable file means); a missing file is ``""``.
    """
    return _decode(path)[0]


def _decode(path) -> tuple:
    """`(text, encoding)`: the file decoded as UTF-8, falling back once.

    A file starting with a UTF-8 byte-order mark (Notepad's "UTF-8 with BOM",
    PowerShell's UTF-8) is read as `utf-8-sig`, which drops the mark; left in
    place it made configparser see no section header on the first line. A file
    without the mark is read exactly as before, and the encoding named here
    says which of the two it was.
    """
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return "", "utf-8"
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig"), "utf-8-sig"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        encoding = locale.getpreferredencoding(False)
        logger.warning("config.ini is not UTF-8, read as %s; the next write stores UTF-8", encoding)
        return data.decode(encoding), encoding  # may raise: neither encoding fits


def write_text(path, text: str) -> None:
    """Replace the file's content in one step, so a reader sees the old text or
    the new one, never half of either.

    A temp file in the same folder written as UTF-8 with the newlines `text`
    already carries (no translation: `newline=""`), then `os.replace`, retried
    a few times when Windows refuses because a reader holds the file. The temp
    is removed on failure and the exception raised to the caller. The same
    recipe as `managers.card_lease_state.write_atomically` and
    `rejected_records._write_live_file` — a shared helper is a separate card.
    """
    path = Path(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(_REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                _fsync_directory(path.parent)
                return
            except PermissionError:
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _fsync_directory(folder: Path) -> None:
    """fsync `folder` after a rename into it, on POSIX (Windows cannot open a
    directory for it). Best effort: a failure is logged, never raised."""
    if os.name == "nt":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError as exc:
        logger.debug("config.ini: the folder %s could not be opened to fsync: %s", folder, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        logger.debug("config.ini: the folder %s could not be fsynced: %s", folder, exc)
    finally:
        os.close(fd)


class LoadedConfig(NamedTuple):
    """What `load_parser` found: the filled parser, the file's newline
    convention, and the encoding the bytes were read as (for the startup log;
    the plan's `(parser, newline)` grew the third field for that line)."""
    parser: configparser.ConfigParser
    newline: str
    encoding: str


def load_parser(path) -> LoadedConfig:
    """The file as a parser: `new_parser()` filled by `read_string(read_text(path))`,
    with the file's newline convention — `"\r\n"` when the bytes contain CRLF,
    else `"\n"` (`os.linesep` for a missing file, which a later write takes).

    A file that does not parse raises `configparser.Error` to the caller; one
    that decodes in neither encoding raises `UnicodeDecodeError`.
    """
    text, encoding = _decode(path)
    parser = new_parser()
    parser.read_string(text)
    if not Path(path).exists():
        newline = os.linesep
    else:
        newline = "\r\n" if "\r\n" in text else "\n"
    return LoadedConfig(parser, newline, encoding)


def serialize(parser: configparser.ConfigParser, newline: str) -> str:
    """The parser as config.ini text, with `newline` between the lines and a
    trailing newline."""
    buffer = io.StringIO()
    parser.write(buffer)
    return newline.join(buffer.getvalue().split("\n"))
