"""Crash-safe writes of the analytics files, and setting aside unreadable ones.

A temporary file replaced over its target with ``os.replace`` is only atomic
across a power loss once its data is on disk: ext4, xfs and btrfs can commit
the rename before the data blocks, leaving the target empty or filled with
NUL bytes (#608). So writers flush and fsync the temporary file before the
replace (``flush_to_disk``), and fsync the directory after it
(``fsync_directory``) so the rename itself is durable.

A file that a crash has already emptied or cut short, or whose JSON isn't
shaped like analytics data (#620), is never deleted: it is moved aside
(``set_aside_unreadable``) and recreated by its next write.
"""

import errno
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import IO, Any, Iterable, Union

logger = logging.getLogger(__name__)


class WrongShape(ValueError):
    """An analytics file holds valid JSON its writers can't add to (#620)."""


# What reading an analytics file that a crash emptied, cut short or filled
# with junk raises: an empty file or invalid JSON, bytes that aren't UTF-8,
# or JSON of another shape (``require_shape``).
UNREADABLE_ERRORS = (json.JSONDecodeError, UnicodeDecodeError, WrongShape)

# What fsync raises on a file system that can write and rename files but
# can't sync them (some network, FUSE and VM shared-folder mounts). Not a
# failed write: the data is as durable there as that file system allows.
_FSYNC_UNSUPPORTED_ERRNOS = frozenset(
    code
    for code in (
        errno.EINVAL,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOSYS", None),
    )
    if code is not None
)


class NotFlushed(OSError):
    """fsync failed for a reason other than the file system not supporting
    it (a failing disk, or delayed-allocation ``ENOSPC``): the data written
    may never reach the disk, so the file must not replace its target. An
    ``OSError``, so writers whose callers already handle a failed write
    let it propagate like one."""


def flush_to_disk(handle: IO[Any]) -> None:
    """Flush ``handle``'s buffer and fsync its file, so its data is on disk
    before the file is renamed over its target.

    A failed flush is a failed write and propagates. A failed fsync raises
    ``NotFlushed``, except one that only says the file system can't fsync
    (``_FSYNC_UNSUPPORTED_ERRNOS``): there the data is as durable as that
    file system allows, and the write goes on."""

    handle.flush()
    sync_descriptor(handle.fileno(), getattr(handle, "name", "?"))


def sync_descriptor(descriptor: int, name: Any = "?") -> None:
    """fsync the file open as ``descriptor`` (``name`` is for the message),
    with ``flush_to_disk``'s rules: ``NotFlushed`` when the fsync fails,
    nothing when the file system can't fsync at all."""

    try:
        os.fsync(descriptor)
    except OSError as error:
        if error.errno in _FSYNC_UNSUPPORTED_ERRNOS:
            return
        raise NotFlushed(
            error.errno,
            f"Unable to flush {name} to disk: {error}",
        ) from error


def remove_temporary(path: Union[str, "os.PathLike[str]"]) -> None:
    """Best effort: remove the temporary file of a write that failed (a
    failed write, flush or fsync, ``NotFlushed`` included, or a failed
    replace), so it isn't left beside its target. Its absence, or a removal
    that fails, is ignored: the caller re-raises the write's own error."""

    try:
        os.remove(path)
    except OSError:
        pass


def abandon_failed_write(
    temporary: Union[str, "os.PathLike[str]"],
    target: Union[str, "os.PathLike[str]"],
    error: OSError,
) -> None:
    """For a writer whose caller must carry on whatever the disk does (a
    points payout's accounting): drop the temporary file of a write that
    failed (``NotFlushed`` included), so ``target`` keeps its previous,
    complete version. The first such failure is logged as a WARNING, later
    ones at DEBUG."""

    global _failed_write_logged
    remove_temporary(temporary)
    with _failed_write_lock:
        first = not _failed_write_logged
        _failed_write_logged = True
    if first:
        logger.warning(
            f"Unable to save analytics file {target} ({error}); its previous "
            "version is kept. Further failures are logged at DEBUG",
            extra={"emoji": ":warning:"},
        )
    else:
        logger.debug(f"Unable to save analytics file {target}: {error}")


_failed_write_logged = False
_failed_write_lock = threading.Lock()


def _directories_can_be_opened() -> bool:
    # Windows can't open a directory with os.open, so the rename there is
    # left to the file system. A crash that loses it leaves the previous
    # complete file, never a truncated one: the new data was fsynced first.
    return os.name != "nt"


def fsync_directory(path: Union[str, "os.PathLike[str]"]) -> None:
    """Best effort: fsync the directory ``path``, so a rename into it reaches
    the disk. Skipped on Windows; an error (a network or FUSE mount that
    refuses, or a failing disk) is ignored, as the rename itself has already
    succeeded. Without it a crash can at worst undo the rename, which leaves
    the previous complete file, since callers fsync the new data before the
    rename."""

    if not _directories_can_be_opened():
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def require_shape(payload: Any, list_keys: Iterable[str] = ()) -> None:
    """Raise ``WrongShape`` unless ``payload``, an analytics file's parsed
    JSON, is an object whose ``list_keys``, when present, are lists."""

    if not isinstance(payload, dict):
        raise WrongShape("it is not a JSON object")
    for key in list_keys:
        if key in payload and not isinstance(payload[key], list):
            raise WrongShape(f'its "{key}" is not a list')


def _utc_stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def set_aside_unreadable(path: Union[str, "os.PathLike[str]"]) -> Path:
    """Move the unreadable file ``path`` to
    ``<name>.invalid-<UTC YYYYmmddTHHMMSSZ>.bak`` in the same directory, and
    return where it went. Nothing is deleted: an earlier set-aside file of
    the same name and second is kept, and this one becomes
    ``<name>.invalid-<stamp>-1.bak`` (``-2``, ... the first free one). The
    name never ends in ``.json``, so nothing that lists the analytics files
    reads it again.

    The free name is found with an exists check before the ``os.replace``,
    which is safe because every caller holds the lock its file's writers
    hold. An ``OSError`` of the move propagates."""

    source = Path(path)
    base = f"{source.name}.invalid-{_utc_stamp()}"
    aside = source.with_name(f"{base}.bak")
    suffix = 1
    while os.path.lexists(aside):
        aside = source.with_name(f"{base}-{suffix}.bak")
        suffix += 1
    os.replace(source, aside)
    fsync_directory(source.parent)
    return aside


def log_set_aside(
    logger: logging.Logger,
    path: Union[str, "os.PathLike[str]"],
    aside: Union[str, "os.PathLike[str]"],
    error: BaseException,
) -> None:
    """Log the WARNING for an analytics file ``set_aside_unreadable`` moved."""

    logger.warning(
        f"Analytics data {path} could not be read ({error}); moved it to "
        f"{aside}, it will be recreated",
        extra={"emoji": ":warning:"},
    )
