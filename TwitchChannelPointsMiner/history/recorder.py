"""The History thread: imports the journal into the database every few
seconds and prunes old raw rows once a day."""

import logging
import os
import threading
import time
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any

from TwitchChannelPointsMiner.history import (
    DEFAULT_RETENTION_DAYS,
    HistoryRefusedError,
    HistoryUnavailableError,
)
from TwitchChannelPointsMiner.history import journal as journal_module
from TwitchChannelPointsMiner.history.backfill import AnalyticsBackfill
from TwitchChannelPointsMiner.history.importer import JournalImporter
from TwitchChannelPointsMiner.history.store import (
    HistorySchemaTooNewError,
    HistorySchemaUnknownError,
    HistoryStore,
    clean_streamer,
)

logger = logging.getLogger(__name__)

POLL_SECONDS = 10
RETENTION_INTERVAL_SECONDS = 24 * 60 * 60
_RETRY_SECONDS = 30
# A failure that repeats logs its traceback at most this often.
WARNING_INTERVAL_SECONDS = 60.0
# How often an idle poll reads the database's version again.  Every write
# reads it first anyway (``HistoryStore.transaction``); this only turns
# History off, and says why, when nothing is being written.
VERSION_CHECK_SECONDS = 60.0
# Databases this process has warned are a newer build's: one warning each,
# however many recorders (a delete without a running one builds its own)
# meet it.
_refusals_warned: set[str] = set()
_refusals_lock = threading.Lock()


@contextmanager
def analytics_file_lock():
    """The lock the miner holds while it rewrites an analytics JSON file."""

    ANALYTICS_FILE_MUTEX: AbstractContextManager[Any]
    try:
        from TwitchChannelPointsMiner.classes.Settings import ANALYTICS_FILE_MUTEX
    except Exception:
        ANALYTICS_FILE_MUTEX = nullcontext()
    with ANALYTICS_FILE_MUTEX:
        yield


def analytics_file_mutex():
    """The miner's lock for its analytics JSON files, or None."""

    try:
        from TwitchChannelPointsMiner.classes.Settings import ANALYTICS_FILE_MUTEX
    except Exception:
        return None
    return ANALYTICS_FILE_MUTEX


class HistoryRecorder(threading.Thread):
    def __init__(
        self,
        store,
        journal_folder,
        interval=POLL_SECONDS,
        retention_days=DEFAULT_RETENTION_DAYS,
        journal=None,
        clock=time.time,
        monotonic=time.monotonic,
    ):
        super(HistoryRecorder, self).__init__(name="History Recorder", daemon=True)
        self.store = store
        self.journal_folder = journal_folder
        self.interval = interval
        self.retention_days = retention_days
        self._journal = journal
        self.clock = clock
        self.monotonic = monotonic
        self.importer = JournalImporter(store, journal_folder, monotonic=monotonic)
        # Serializes imports with deletes.
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        # Set to poll before the interval is up (an import was requested).
        self._wake = threading.Event()
        self._last_retention = None
        self._last_warning = {}
        # The analytics JSON import (see backfill.py), if any.
        self.backfill = None
        # Why History is off for this run (the database was written by a
        # newer build), or None.
        self.refused = None
        # When the version was last read (``monotonic``), or None.
        self._last_version_check = None

    # -- thread ----------------------------------------------------------------
    def run(self):
        while not self._stop_event.is_set():
            if self._initialize():
                break
            if self.refused is not None:
                # Off for this run: nothing to import into, and nothing to
                # retry.  The journal keeps what it can't import.
                return
            self._stop_event.wait(_RETRY_SECONDS)
        while not self._stop_event.is_set():
            self.poll_once()
            if self.refused is not None:
                return
            self._wake.wait(self.interval)
            self._wake.clear()
        # The miner wrote run_end before stopping History: take it in.
        self.poll_once()

    def stop(self):
        self._stop_event.set()
        self._wake.set()

    def _warn(self, message):
        """Log the current exception; a repeat within the interval logs one
        DEBUG line without the traceback."""

        now = self.monotonic()
        last = self._last_warning.get(message)
        if last is None or now - last >= WARNING_INTERVAL_SECONDS:
            self._last_warning[message] = now
            logger.warning(message, exc_info=True)
        else:
            logger.debug("%s (repeated)", message)

    def _initialize(self):
        # Under the lock deletes and imports hold, so a refusal is decided
        # once, and nothing opens the database after it.
        with self._lock:
            if self.refused is not None:
                return False
            try:
                self.store.initialize()
                self._last_version_check = self.monotonic()
                return True
            except HistorySchemaTooNewError as error:
                self._refuse(error)
                return False
            except Exception:
                self._warn("Unable to open the History database")
                return False

    def _refuse(self, error):
        """History is off for this run: a newer build wrote the database."""

        self.refused = str(error)
        self.store.ready = False
        key = os.path.normcase(os.path.abspath(self.store.path))
        with _refusals_lock:
            first = key not in _refusals_warned
            _refusals_warned.add(key)
        if first:
            logger.warning("%s", error)
        else:
            logger.debug("%s", error)

    def _still_usable(self):
        """Check the open database's version again before using it: a newer
        build may have upgraded it since (History then turns off for the
        run).  False when it can't be used now.  When the version can't be
        read, or the file is gone or no longer an SQLite database, the store
        is no longer ready, so it is opened again (and checked) before the
        next use."""

        self._last_version_check = self.monotonic()
        try:
            version = self.store.check_version()
        except HistorySchemaTooNewError as error:
            self._refuse(error)
            return False
        except Exception:
            self.store.ready = False
            self._warn("Unable to check the History database's version; retrying")
            return False
        if version is None:
            self.store.ready = False
        return True

    def _version_check_due(self):
        last = self._last_version_check
        return last is None or self.monotonic() - last >= VERSION_CHECK_SECONDS

    def _version_error(self, error):
        """True when ``error`` is a write finding the database's version
        newer (History turns off) or unreadable (opened again later); see
        ``HistoryStore.transaction``."""

        if isinstance(error, HistorySchemaTooNewError):
            self._refuse(error)
            return True
        if isinstance(error, HistorySchemaUnknownError):
            self.store.ready = False
            self._warn("Unable to check the History database's version; retrying")
            return True
        return False

    def _raise_unusable(self, error):
        """For a delete or an import request whose write found the version
        newer or unreadable: raise what the dashboard shows."""

        if self.refused is not None:
            raise HistoryRefusedError(self.refused) from error
        raise HistoryUnavailableError(
            "History can't read its database's version"
        ) from error

    def _recover(self, error):
        """After an import failed: True when the caller should stop, because
        the database is a newer build's or its version can't be read (any
        error may come from an upgrade made since the last check), or it
        was rebuilt after corruption, or couldn't be."""

        # A write that found the version newer is decided on that: reading
        # it again could fail, or find the file moved aside since.
        if self._version_error(error):
            return True
        if not self._still_usable() or not self.store.ready:
            return True
        try:
            return self.store.recover_if_corrupt(error)
        except HistorySchemaTooNewError as refusal:
            self._refuse(refusal)
            return True
        except Exception:
            # The thread keeps running and initializes again.
            self.store.ready = False
            self._warn("Unable to rebuild the History database; retrying")
            return True

    @contextmanager
    def _version_errors_raised(self):
        """A delete's write that found the version newer or unreadable
        raises what the dashboard shows."""

        try:
            yield
        except (HistorySchemaTooNewError, HistorySchemaUnknownError) as error:
            self._version_error(error)
            self._raise_unusable(error)

    @property
    def journal(self):
        """The miner's journal in this process (looked up when used)."""

        return journal_module.JOURNAL if self._journal is None else self._journal

    def _sync_active_run(self):
        journal = self.journal
        same_folder = journal.running and journal.folder is not None
        if same_folder:
            try:
                same_folder = os.path.samefile(journal.folder, self.journal_folder)
            except OSError:
                same_folder = False
        self.store.active_run = journal.run if same_folder else None
        return same_folder

    def poll_once(self):
        """Import what is pending; returns False when it failed."""

        # A claim the journal could not write when Twitch accepted it is
        # written now (it never raises), so this poll can import it.
        retry = getattr(self.journal, "retry_unwritten_claims", None)
        if retry is not None:
            retry()
        with self._lock:
            if self.refused is not None:
                return False
            if (
                self.store.ready
                and self._version_check_due()
                and not self._still_usable()
            ):
                return False
            if not self.store.ready and not self._initialize():
                return False
            self._sync_active_run()
            if not self._drop_obsolete_request():
                return False
            try:
                self.importer.poll()
            except Exception as error:
                # The analytics import waits for the journal import.
                self._set_import_failing(True)
                if self._recover(error):
                    return False
                self._warn("Unable to import the History journal; retrying")
                return False
            if not self._import_analytics(
                getattr(self.importer, "stalled", False) is True
            ):
                return False
            self._maybe_apply_retention()
            # False when retention found the version newer or unreadable.
            return self.refused is None and self.store.ready

    def _drop_obsolete_request(self):
        """False when the poll should stop here (the version check failed)."""

        if self.backfill is None:
            return True
        try:
            self.backfill.drop_obsolete_request()
        except Exception as error:
            if self._version_error(error):
                return False
            # The analytics import's own poll clears it too.
            self._warn("Unable to clear the analytics import request; retrying")
        return True

    def _set_import_failing(self, failing):
        if self.backfill is not None:
            self.backfill.failing = failing

    def _import_analytics(self, journal_stalled=False):
        """False when the poll should stop here (see ``_recover``).

        ``journal_stalled``: the journal import stopped at a file it can't
        read.  That holds up this import only while there is no journal
        record to start from."""

        if self.backfill is None:
            return True
        try:
            if self.backfill.poll():
                # Imported rows older than the retention window are pruned
                # now rather than after a day.
                self._last_retention = None
            self._set_import_failing(
                self.backfill.read_failed is True
                or (journal_stalled and self.backfill.blocked_by_journal is True)
            )
        except Exception as error:
            self._set_import_failing(True)
            if self._recover(error):
                return False
            self._warn("Unable to import the analytics data into History; retrying")
        return True

    def request_import(self):
        """Import the analytics data now (the dashboard's button); returns
        the import's status."""

        if self.backfill is None:
            raise HistoryUnavailableError("History cannot import analytics data")
        with self._lock:
            # Like a delete: a newer version's database (found now or
            # earlier) says why instead of "starting" or "not running" (its
            # thread has stopped), and nothing is saved in it.
            if self.refused is not None:
                raise HistoryRefusedError(self.refused)
            # Checked under the lock the last poll takes after stop(): a
            # request saved here is seen by that poll at the latest.
            if not self.accepts_imports():
                raise HistoryUnavailableError("History is not running")
            if self.store.ready and not self._still_usable():
                if self.refused is not None:
                    raise HistoryRefusedError(self.refused)
                raise HistoryUnavailableError(
                    "History can't read its database's version"
                )
            if not self.store.ready and not self._initialize():
                if self.refused is not None:
                    raise HistoryRefusedError(self.refused)
                raise HistoryUnavailableError("History is still starting")
            try:
                self.backfill.request()
            except Exception as error:
                if self._version_error(error):
                    self._raise_unusable(error)
                raise
        self._wake.set()
        return self.backfill.status()

    def accepts_imports(self):
        """False once History is stopping or stopped: nothing would import
        a request until the next start."""

        if self._stop_event.is_set():
            return False
        return self.ident is None or self.is_alive()

    def drain(self):
        """One last import (the miner stopped)."""

        return self.poll_once()

    def _maybe_apply_retention(self):
        now = self.monotonic()
        if (
            self._last_retention is not None
            and now - self._last_retention < RETENTION_INTERVAL_SECONDS
        ):
            return
        try:
            self.store.apply_retention(
                now=self.clock(), retention_days=self.retention_days
            )
            self._last_retention = now
        except Exception as error:
            if not self._version_error(error):
                self._warn("Unable to prune old History rows")

    # -- deleting ----------------------------------------------------------------
    def delete_streamer(self, streamer, remove_source=None):
        """Delete one streamer's History.

        Everything the miner journalled for the streamer before this moment
        stays deleted, even records not imported yet; records written after
        it are new.  ``remove_source`` (deleting the analytics JSON) runs under
        the miner's analytics file lock once History is cleared.  Only that
        step holds the lock: the miner's analytics JSON writes take it too,
        and must not wait for the import and database delete.
        """

        streamer = clean_streamer(streamer)
        with self._lock:
            if not streamer:
                _remove_source(remove_source)
                return {}
            if self.refused is not None:
                raise HistoryRefusedError(self.refused)
            if self.store.ready and not self._still_usable():
                if self.refused is not None:
                    raise HistoryRefusedError(self.refused)
                raise HistoryUnavailableError(
                    "History can't read its database's version"
                )
            if not self.store.ready and not self._initialize():
                if self.refused is not None:
                    raise HistoryRefusedError(self.refused)
                raise HistoryUnavailableError("History is still starting")
            try:
                self.importer.poll()
            except (HistorySchemaTooNewError, HistorySchemaUnknownError) as error:
                self._version_error(error)
                self._raise_unusable(error)
            except Exception:
                logger.debug("Import before a History delete failed", exc_info=True)
            writing_here = self._sync_active_run()
            deleted_at = self.clock()

            counts = {}
            decided = []

            # The database's write lock is taken before anything changes, and
            # the rows are deleted (not yet committed) before the cutoff is
            # saved: a delete that cannot get the lock, or whose rows cannot
            # be deleted, fails having changed nothing.  Saving the cutoff
            # beside the journal is the point where the delete happens: the
            # database is rebuilt from the journal after corruption, and the
            # cutoff must survive that.  Only once it is saved does the
            # streamer's watch end (``Journal.delete_cutoff``).  If the commit
            # then fails, the importer finishes the delete from the saved
            # cutoff before it imports anything else
            # (``JournalImporter.apply_saved_deletes``).
            try:
                with (
                    self._version_errors_raised(),
                    self.store.transaction() as connection,
                ):

                    def save(position):
                        # Saved with the cutoff: a rebuilt database must not
                        # count them again (restore_deleted_drops).
                        drops = self.store.drop_claims_of(streamer, connection)
                        counts.update(
                            self.store.delete_streamer(
                                streamer,
                                position[0],
                                position[1],
                                deleted_at=deleted_at,
                                connection=connection,
                            )
                        )
                        self.importer.save_delete(
                            streamer, position[0], position[1], deleted_at, drops
                        )
                        decided.append(position)

                    position = (
                        self.journal.delete_cutoff(streamer, save)
                        if writing_here
                        else None
                    )
                    if position is None:
                        save(self.importer.end_position())
            finally:
                if decided and writing_here:
                    # The delete happened once its cutoff was saved, even if
                    # the commit failed: the streamer's next stream update
                    # must be recorded again.
                    self.journal.forget(streamer)
            _remove_source(remove_source)
            return counts


def _remove_source(remove_source):
    if remove_source is not None:
        with analytics_file_lock():
            remove_source()


def build_recorder(
    analytics_path,
    retention_days=DEFAULT_RETENTION_DAYS,
    import_analytics=False,
    streamers=None,
):
    """The account's recorder.  It imports the analytics JSON of the
    streamers ``streamers()`` lists (see ``backfill.py``): by itself with
    ``import_analytics``, otherwise when the dashboard asks."""

    store = HistoryStore(os.path.join(analytics_path, "history.sqlite3"))
    recorder = HistoryRecorder(
        store,
        os.path.join(analytics_path, "history"),
        retention_days=retention_days,
    )
    recorder.backfill = AnalyticsBackfill(
        store,
        analytics_path,
        recorder.importer,
        streamers,
        monotonic=recorder.monotonic,
        file_mutex=analytics_file_mutex(),
        automatic=import_analytics is True,
    )
    return recorder
