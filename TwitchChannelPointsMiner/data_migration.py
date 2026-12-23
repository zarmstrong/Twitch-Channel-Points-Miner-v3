"""Version and migrate user-owned analytics data files."""

import json
import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path

from TwitchChannelPointsMiner.durable_files import (
    UNREADABLE_ERRORS,
    flush_to_disk,
    fsync_directory,
    log_set_aside,
    require_shape,
    set_aside_unreadable,
)

logger = logging.getLogger(__name__)

ANALYTICS_DATA_VERSION = 1

# Rewritten wholesale on every update (a watch cycle for now_watching.json,
# any dashboard preference change for dashboard_prefs.json), never durable
# per-streamer analytics data, so neither carries a "version" field and both
# are exempt from the versioned-JSON-object migration below. Without this,
# a file that's read-modified-written wholesale elsewhere loses whatever
# "version" a migration attempt added the moment anything next changes it -
# making every later launch see it as unmigrated again, hit the same
# already-created backup file, and fail hard.
UNVERSIONED_ANALYTICS_FILES = {"now_watching.json", "dashboard_prefs.json"}


class DataMigrationError(ValueError):
    pass


def _migrate_json_file(path, current_version):
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise DataMigrationError(
            f"Unable to read analytics data {path}: {error}"
        ) from error
    try:
        payload = json.loads(raw.decode("utf-8"))
        # Only that it is an object: the lists in it are checked by the
        # streamer's next write, so one of the wrong type in a file that
        # can't be moved aside doesn't stop the miner here.
        require_shape(payload)
    except UNREADABLE_ERRORS as error:
        # Empty, cut short or not UTF-8: what an unclean shutdown leaves of a
        # file being written (#608); or not a JSON object (#620). Kept aside
        # rather than stopping the miner; the file's next write recreates it.
        try:
            aside = set_aside_unreadable(path)
        except OSError as move_error:
            raise DataMigrationError(
                f"Unable to read analytics data {path}: {error}; and unable to "
                f"move it aside: {move_error}"
            ) from move_error
        log_set_aside(logger, path, aside, error)
        return False

    version = payload.get("version", 0)
    if not isinstance(version, int):
        raise DataMigrationError(f"Analytics data version in {path} must be an integer")
    if version > current_version:
        raise DataMigrationError(
            f"Analytics data {path} uses unsupported version {version}; "
            f"this release supports up to {current_version}"
        )
    if version == current_version:
        return False

    backup = path.with_name(f"{path.name}.v{version}.bak")
    if backup.exists():
        raise DataMigrationError(f"Refusing to overwrite existing {backup}")

    payload["version"] = current_version
    mode = stat.S_IMODE(path.stat().st_mode)
    descriptor = None
    temporary = None
    backup_created = False
    try:
        # Once the file is replaced the backup holds the only copy of the old
        # data, so it reaches the disk first: a crash right after the
        # migration must not leave it empty (#609). Written from the bytes
        # just parsed rather than copied, so the handle that fsyncs it can
        # write (Windows only fsyncs those) even when the file is read-only;
        # its mode and times are copied after, as shutil.copy2 did.
        with open(backup, "xb") as backup_handle:
            backup_created = True
            backup_handle.write(raw)
            flush_to_disk(backup_handle)
        shutil.copystat(path, backup)
        # And its name, before the replace: a crash after the replace must
        # not keep the migrated file and lose the backup's directory entry.
        fsync_directory(path.parent)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".migrating", dir=path.parent
        )
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            json.dump(payload, handle, indent=4, ensure_ascii=False)
            flush_to_disk(handle)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        fsync_directory(path.parent)
    except Exception:
        if descriptor is not None:
            # Best effort too: its error must not skip the removals below
            # nor replace the migration's own.
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            _remove_made_file(temporary)
        if backup_created:
            # Never one that appeared since the check above.
            _remove_made_file(backup, blocks_next_start=True)
        raise
    return True


def _remove_made_file(path: Path, blocks_next_start: bool = False) -> None:
    """Best effort: remove a file a failed migration made (the temporary
    file, the backup) without ever raising, so the caller re-raises the
    migration's own error rather than the cleanup's (#614).

    Both files take the source's mode, and Windows refuses to delete a
    read-only file, so a refused removal is retried once with the owner's
    write bit set. If the file still can't be removed it is named in a
    WARNING; for the backup, that it must be removed by hand, since every
    later start refuses to overwrite it."""

    try:
        os.unlink(path)
        return
    except FileNotFoundError:
        return
    except PermissionError:
        pass
    except OSError as error:
        _log_left_behind(path, error, blocks_next_start)
        return
    try:
        os.chmod(path, stat.S_IMODE(os.stat(path).st_mode) | stat.S_IWRITE)
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError as error:
        _log_left_behind(path, error, blocks_next_start)


def _log_left_behind(path: Path, error: OSError, blocks_next_start: bool) -> None:
    advice = (
        "; remove it by hand, or every later start refuses to overwrite it"
        if blocks_next_start
        else ""
    )
    logger.warning(
        f"Unable to remove {path} after a failed analytics migration "
        f"({error}){advice}",
        extra={"emoji": ":warning:"},
    )


def migrate_analytics_directory(directory):
    path = Path(directory)
    if path.is_symlink():
        raise DataMigrationError(
            f"Refusing to migrate symlinked analytics directory {path}"
        )
    if not path.is_dir():
        return 0
    candidates = [
        file_path
        for file_path in sorted(path.glob("*.json"))
        if not file_path.is_symlink()
        and file_path.is_file()
        and file_path.name not in UNVERSIONED_ANALYTICS_FILES
    ]
    return sum(
        _migrate_json_file(file_path, ANALYTICS_DATA_VERSION)
        for file_path in candidates
    )
