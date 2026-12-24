# -*- coding: utf-8 -*-

"""Stable application runner and Docker configuration compatibility layer."""

import argparse
import dis
import gc
import hashlib
import logging
import math
import os
import shutil
import sys
import threading
import time
import types
from pathlib import Path

from TwitchChannelPointsMiner.config_editor import (
    CONFIG_FILE_MUTEX,
    WEB_CONFIG_FILENAME,
    ConfigEditError,
    migrate_web_config,
)
from TwitchChannelPointsMiner.config_migration import (
    ConfigChangedError,
    ConfigMigrationError,
    convert_runner,
    late_import_repair,
    late_imports_backup,
    migrate_config,
    reads_text,
    update_current_version_backup,
    write_config,
)

DEFAULT_CONFIG_DIR = Path("/usr/src/app/config")
DEFAULT_LEGACY_RUNNER = Path("/usr/src/app/run.py")
DEFAULT_CONFIG_TEMPLATE = Path("/usr/src/app/config.example.py")
logger = logging.getLogger(__name__)


def _load_config(path: Path, attempts: int = 3) -> types.ModuleType:
    # The dashboard writes config.py under this lock, and so does a repair
    # below: migrate and read it under it too, so neither a migration nor
    # this read sees a write in progress.
    with CONFIG_FILE_MUTEX:
        return _load_config_locked(path, attempts)


def _load_config_locked(path: Path, attempts: int) -> types.ModuleType:
    try:
        migrated = migrate_config(path)
    except (ConfigMigrationError, OSError) as error:
        raise RuntimeError(
            f"Unable to migrate configuration {path}: {error}"
        ) from error
    if migrated:
        logger.info("Migrated configuration schema in %s", path)
    try:
        migrated_dashboard = migrate_web_config(path)
    except (ConfigEditError, OSError) as error:
        message = (
            str(error)
            if isinstance(error, ConfigEditError)
            else "legacy configuration could not be accessed"
        )
        raise RuntimeError(
            f"Unable to migrate dashboard configuration: {message}"
        ) from error
    if migrated_dashboard:
        logger.info("Migrated dashboard configuration into %s", path)
    raw = path.read_bytes()
    # Decoded as read_text() would, with universal newlines.
    original_source = source = (
        raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    )
    # Each repair moves one import the config's own load showed is read
    # before it runs, so there is at most one per name the migration imports.
    moved: list[str | None] = []
    while True:
        if moved:
            # Free the failed run's module and frames first (its functions
            # and globals reference each other), so what it holds, such as an
            # open file or a lock, is released before the config runs again.
            gc.collect()
        try:
            module = _exec_config(path, source)
            break
        except NameError as error:
            traceback = error.__traceback__
            # Not None: a caught exception holds the traceback of the frames
            # it was raised through, this one included.
            assert traceback is not None
            while traceback.tb_next is not None:
                traceback = traceback.tb_next
            if traceback.tb_frame.f_code.co_filename != str(path):
                raise
            name = getattr(error, "name", None)
            # UnboundLocalError and an unset free variable come from a
            # function's own binding, which a module import can't supply.
            repaired = (
                late_import_repair(original_source, [*moved, name], path.name)
                if type(error) is NameError
                and name
                and name not in moved
                and _reads_a_global(traceback, name)
                else None
            )
            if repaired is None:
                raise RuntimeError(
                    f"Configuration error in {path}: {name or 'A name'} is used "
                    "but not defined. Add or correct the required import."
                ) from error
            moved.append(name)
            source = repaired
            traceback = None
    required = ("MINER_CONFIG", "STREAMERS", "MINE_CONFIG", "ANALYTICS_CONFIG")
    missing = [name for name in required if not hasattr(module, name)]
    if missing:
        raise RuntimeError(f"Configuration is missing: {', '.join(missing)}")
    # The bytes this module ran, so the watcher takes neither them nor the
    # repair saved below for an edit, and still sees one saved meanwhile.
    loaded_digest = hashlib.sha256(raw).digest()
    if moved:
        loaded_digest = _save_late_import_repair(
            path, original_source, source, moved, loaded_digest
        )
        if loaded_digest is None:
            # The file changed while it loaded: load the newer one instead,
            # so the miner doesn't start with settings the file no longer has.
            if attempts > 1:
                # Release what the discarded run holds before the newer runs.
                del module
                gc.collect()
                return _load_config_locked(path, attempts - 1)
            raise RuntimeError(
                f"{path} kept changing while it loaded. Start again once it is "
                "saved."
            )
    module.__loaded_digest__ = loaded_digest
    # Schema migration removes conventional password entries from disk. Keep
    # the runtime guard for dynamically assembled dictionaries that cannot be
    # rewritten safely without executing user configuration first.
    if module.MINER_CONFIG.pop("password", None) is not None:
        logger.warning(
            "Removed obsolete Twitch password from MINER_CONFIG; "
            "authentication uses the TV activation flow."
        )
    return module


# The instructions that look a name up in the module (or a class body, then
# the module); a module import supplies the name for these only.
_GLOBAL_LOADS = frozenset({"LOAD_GLOBAL", "LOAD_NAME", "LOAD_FROM_DICT_OR_GLOBALS"})


def _reads_a_global(traceback, name):
    """Whether the NameError at traceback came from a module-level lookup
    (in a function, a class body or the module), rather than an enclosing
    function's variable that isn't set yet."""
    code = traceback.tb_frame.f_code
    for instruction in dis.get_instructions(code):
        if instruction.offset == traceback.tb_lasti:
            return instruction.opname in _GLOBAL_LOADS
    return name not in code.co_freevars


def _exec_config(path, source):
    module = types.ModuleType("twitch_miner_user_config")
    module.__file__ = str(path)
    # Configs generated before StreamerSource was added to the migration output
    # can already contain streamer_source_priority without its import. The audit
    # marker lets us support those generated files without masking mistakes in
    # user-authored configs.
    if path.with_name(".converted-from-run-py").is_file():
        from TwitchChannelPointsMiner.classes.Settings import StreamerSource

        # A module takes any attribute; typeshed's ModuleType declares none
        # beyond its own.
        module.StreamerSource = StreamerSource  # type: ignore[attr-defined]
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


def _save_late_import_repair(path, original_source, source, moved, loaded_digest):
    """Save the imports _load_config moved to the top of config.py.

    Returns the digest of what config.py holds for the loaded module: the
    saved repair, or loaded_digest when it wasn't saved. Returns None when
    config.py no longer holds original_source, and leaves it as it is.
    """
    imports = "imports" if len(moved) > 1 else "import"
    loaded = (
        f"{path} used {', '.join(moved)} above the {imports} an earlier "
        f"migration placed below that use, so loading it added the {imports} "
        "at the top of the file. Its top-level code ran "
        f"{len(moved) + 1} times while loading."
    )
    # Not config.py.v<N>.bak: the next schema upgrade keeps the repaired file
    # under that name, and would refuse to replace a backup that differs.
    backup = late_imports_backup(path)
    changed = (
        "%s The file changed while it loaded, so the repair wasn't saved and "
        "the newer file is loaded instead."
    )
    try:
        # The dashboard writes config.py under this lock. Hold it and save
        # only over the text that was loaded, so a newer edit isn't lost.
        with CONFIG_FILE_MUTEX:
            if not reads_text(path, original_source):
                logger.warning(changed, loaded)
                return None
            # Not in place when the file can't be replaced, as on a Docker
            # bind mount of the file itself: a write that fails part way
            # there could leave it damaged, while the repair runs anyway.
            written = write_config(
                path,
                original_source,
                source,
                backup,
                expected=original_source,
                in_place=False,
            )
            # The late-imports backup holds the replaced text now. A copy of
            # it a password removal kept gets the repair too, so the next
            # schema upgrade can reuse it. When that fails, the copy stays:
            # recovery can still use it, and the upgrade replaces it.
            stale = update_current_version_backup(path, original_source, source)
    except ConfigChangedError:
        logger.warning(changed, loaded)
        return None
    except (ConfigMigrationError, OSError, ValueError) as error:
        if not reads_text(path, original_source):
            logger.warning(changed, loaded)
            return None
        logger.warning(
            "%s This start uses the repaired copy, but it couldn't be saved "
            "(%s): add the import near the top of %s yourself.",
            loaded,
            error,
            path.name,
        )
        return loaded_digest
    logger.warning("%s The original is kept as %s.", loaded, backup.name)
    if stale is not None:
        logger.warning(
            "%s couldn't be updated with the repair, so it still holds the "
            "text from before it, like %s. The next schema upgrade replaces "
            "it while %s is kept.",
            stale.name,
            backup.name,
            backup.name,
        )
    # What was saved, not what the file holds by now: an edit saved since
    # hasn't been loaded.
    return hashlib.sha256(written).digest()


def _streamer_username(streamer):
    value = getattr(streamer, "username", streamer)
    return str(value).lower().strip()


def _config_digest(path):
    return hashlib.sha256(path.read_bytes()).digest()


def _freeze(value):
    if isinstance(value, bool):
        # Apart from 1 and 0, which the miner doesn't read as on and off.
        return ("bool", value)
    if value is None or isinstance(value, (int, float, str)):
        return value
    if isinstance(value, dict):
        return tuple(sorted((key, _freeze(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if hasattr(value, "name") and hasattr(value, "value"):
        return (value.__class__.__name__, value.name)
    slots = getattr(value, "__slots__", ())
    if slots:
        return (
            value.__class__.__name__,
            tuple(
                (name, _freeze(getattr(value, name)))
                for name in slots
                if hasattr(value, name)
            ),
        )
    return repr(value)


def _streamer_settings_snapshot(streamer):
    return _freeze(getattr(streamer, "settings", None))


def _mined_streamers(config):
    """STREAMERS, or none while the Explicit streamers source is off."""
    if config.MINE_CONFIG.get("streamers_enabled", True) is not True:
        return []
    return list(config.STREAMERS)


def _blacklist(mine_config):
    """MINE_CONFIG["blacklist"] as the usernames it names: lowercase, without
    blanks or repeats, in order."""
    value = mine_config.get("blacklist")
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set, frozenset)):
        return []
    return [
        username
        for username in dict.fromkeys(
            str(username).lower().strip() for username in value
        )
        if username
    ]


def _settings(mine_config, defaults):
    """The settings' values with their types: the miner turns a switch on
    only when it `is True`, so 1 -> True is a change although 1 == True."""
    return tuple(
        (type(value), value)
        for value in (
            mine_config.get(key, default) for key, default in defaults.items()
        )
    )


def _switch_on(settings):
    """Whether the first of _settings' values turns its switch on."""
    return settings[0][1] is True


def _watch_config(path, miner, initial_config, interval):
    from TwitchChannelPointsMiner.classes.Settings import Events

    # What the initial load ran: an edit saved since then is still new.
    digest = getattr(initial_config, "__loaded_digest__", None) or _config_digest(path)
    # Set by a pass that raised, which may have changed live values before
    # it did: until a pass goes through, the file is loaded even when its
    # bytes are those last applied, so restoring them repairs those values
    # (#598).
    reload_incomplete = False
    # The badge check a category or settings refresh asked for: kept until
    # it has run, as the refresh that asked isn't run again (#599).
    badge_check_pending = False
    initial_streamers = _mined_streamers(initial_config)
    # The list mine() reads (run_config puts it in place): changed in place,
    # so the miner's scheduled discovery reads the reloaded one.
    live_blacklist = initial_config.MINE_CONFIG.setdefault("blacklist", [])
    # What the miner was last given: the shared list is changed by the
    # miner under its lock, so this is the watcher's own record.
    # None after a failed apply: the next pass applies what the file says.
    applied_blacklist: list[str] | None = _blacklist(initial_config.MINE_CONFIG)
    blocked = set(applied_blacklist or ())
    # Channels that left the blacklist are loaded again by their sources.
    # Kept until that is done: the refreshes until a reload goes through
    # to the end, the follow list until Twitch returns it.
    pending_unblock = False
    pending_follow_reload = False
    # Startup doesn't load a blacklisted channel from STREAMERS.
    known_streamers = {
        _streamer_username(streamer)
        for streamer in initial_streamers
        if _streamer_username(streamer) not in blocked
    }
    # The STREAMERS entries an add_streamers call that raised was given: it
    # may have added some, or marked a channel another source loaded as
    # configured, before it did. Until a pass gets to the end, the file's
    # STREAMERS is compared with these too, so a save (or the exact bytes)
    # that takes them off again removes them (#607). One the file still
    # lists is passed again, and add_streamers adds only what it doesn't
    # track.
    attempted_streamers: set[str] = set()
    # The removals of a remove_streamers call that raised: asked for again
    # until a call goes through, so a channel another source keeps, whose
    # hand-over to that source failed, gets it. Those it retired are gone
    # and asking again does nothing for them (#605).
    pending_removals: set[str] = set()
    # A channel that left STREAMERS, Followers, the badge campaigns or the
    # blacklist is looked for in the mined categories (and badge campaigns)
    # again. Those triggers fire once, so this stays set until a pass gets
    # to the end:
    # a refresh that raised is retried by the next pass (#596).
    source_recheck_pending = False
    streamer_snapshot = {
        _streamer_username(streamer): _streamer_settings_snapshot(streamer)
        for streamer in initial_streamers
    }
    live_categories = initial_config.MINE_CONFIG.setdefault("categories", [])
    # The categories the miner last refreshed with: live_categories, which
    # the scheduled refresh reads, changes before the refresh, and a failed
    # refresh must still be retried (#593).
    applied_categories = list(live_categories)
    hot_reload_mine_defaults: dict[str, object] = {
        "categories_enabled": True,
        "wildcard_categories": False,
        "wildcard_category_limit": 10,
        "wildcard_category_streamer_limit": 1,
        "wildcard_category_pin_active": True,
        "wildcard_quests": False,
        "category_drops_override_streamers": False,
    }
    for key, default in hot_reload_mine_defaults.items():
        initial_config.MINE_CONFIG.setdefault(key, default)
    # The Followers and Badge campaigns switches, applied by the miner's
    # refresh_followers and refresh_badge_drops.
    followers_defaults = {"followers": False, "followers_watch_streak": None}
    badge_defaults = {"auto_mine_badge_drops": False}
    # streamers_enabled applies through the STREAMERS additions and removals.
    hot_reload_mine_keys = (
        "categories",
        "blacklist",
        "streamers_enabled",
        *hot_reload_mine_defaults,
        *followers_defaults,
        *badge_defaults,
    )
    live_hot_reload_settings = _settings(
        initial_config.MINE_CONFIG, hot_reload_mine_defaults
    )
    live_followers = _settings(initial_config.MINE_CONFIG, followers_defaults)
    live_badges = _settings(initial_config.MINE_CONFIG, badge_defaults)
    # Badge campaigns were turned off while a channel another source keeps
    # still lacked a part of its loading: refresh_badge_drops is called again
    # until it has it (#658).
    badge_channels_unfinished = False
    restart_snapshot = {
        "miner": _freeze(initial_config.MINER_CONFIG),
        "analytics": _freeze(initial_config.ANALYTICS_CONFIG),
        "mine": _freeze(
            {
                key: value
                for key, value in initial_config.MINE_CONFIG.items()
                if key not in hot_reload_mine_keys
            }
        ),
    }

    while not miner.running:
        time.sleep(0.1)
    while miner.running and miner.ws_pool is None:
        time.sleep(1)
    while miner.running:
        time.sleep(interval)
        # The loading errors this pass keeps to raise at its end: a later
        # step that raises first doesn't hide them from the log.
        loading_errors: list[Exception] = []
        try:
            current_digest = _config_digest(path)
            if current_digest == digest and not reload_incomplete:
                continue
            try:
                updated = _load_config(path)
            except SystemExit as error:
                # Loading runs the file's own code. An exit() there isn't an
                # Exception, so it would end this thread, and with it every
                # later reload, without a log line (#617).
                code = "" if error.code is None else repr(error.code)
                raise RuntimeError(f"config.py called exit({code})") from error
            updated_blacklist = _blacklist(updated.MINE_CONFIG)
            updated_blocked = set(updated_blacklist)
            updated_streamers = {
                _streamer_username(streamer): streamer
                for streamer in _mined_streamers(updated)
                if _streamer_username(streamer) not in updated_blocked
            }
            # As the file gives them: add_streamers fills in the defaults of
            # the objects it loads, which the next load of the same file
            # doesn't have, so a snapshot taken after it reports a settings
            # change on every later save (#607).
            updated_streamer_snapshot = {
                username: _streamer_settings_snapshot(streamer)
                for username, streamer in updated_streamers.items()
            }
            # First, so no source loads a channel just blacklisted. One that
            # left the list is loaded again by its sources below: STREAMERS
            # through the additions, the others through their refreshes.
            if updated_blacklist != applied_blacklist:
                try:
                    miner.apply_blacklist(updated_blacklist, live_blacklist)
                except Exception:
                    # It may have published the new names and retired some
                    # channels before it raised. Count them as blocked, so a
                    # save that takes them off again reloads their sources,
                    # and apply whatever the next save says, even the list
                    # last applied. A STREAMERS entry among them is added
                    # again once unblocked (one still tracked is adopted).
                    applied_blacklist = None
                    blocked |= updated_blocked
                    known_streamers -= updated_blocked
                    attempted_streamers -= updated_blocked
                    raise
                # Once applied: a reload that fails before retries it.
                if blocked - updated_blocked:
                    pending_unblock = pending_follow_reload = True
                applied_blacklist = updated_blacklist
                blocked = updated_blocked
                # Retired now: a STREAMERS entry it names is added again once
                # unblocked, even if this pass fails before its end.
                known_streamers -= updated_blocked
                attempted_streamers -= updated_blocked
            unblocked = pending_unblock
            additions = [
                streamer
                for username, streamer in updated_streamers.items()
                if username not in known_streamers
            ]
            # Raised at the end of the pass: the rest of it still runs in
            # its order, so the entries this save takes out go (after the
            # follow list, which may keep them) also while an addition keeps
            # failing on every poll (#607).
            addition_error = None
            if additions:
                added = {_streamer_username(streamer) for streamer in additions}
                # Entries an earlier addition failed on: it may have left
                # them tracked without their subscriptions or the Drops
                # worker, which finish_loading gives them. Run whatever this
                # addition does, so another entry that keeps failing can't
                # hold them back.
                retrying = attempted_streamers & added
                try:
                    miner.add_streamers(additions)
                except Exception as error:
                    addition_error = error
                    loading_errors.append(error)
                    attempted_streamers |= added
                else:
                    known_streamers |= added
                    attempted_streamers -= added
                if retrying:
                    try:
                        miner.finish_loading(retrying)
                    except Exception as error:
                        if addition_error is None:
                            addition_error = error
                        loading_errors.append(error)
                        # Finished on a later pass.
                        attempted_streamers |= retrying
                        known_streamers -= retrying
            # After the additions, so a channel added to STREAMERS isn't
            # loaded with a followed channel's settings, and before the
            # removals, so one that leaves STREAMERS and is followed stays.
            followers_turned_off = False
            updated_followers = _settings(updated.MINE_CONFIG, followers_defaults)
            # What the miner was last given. It runs ahead of live_followers
            # when an apply raised partway, having applied the settings it
            # got to: a save that goes back to live_followers must still
            # apply (#604).
            published_followers = _settings(
                initial_config.MINE_CONFIG, followers_defaults
            )
            if (
                updated_followers != live_followers
                or updated_followers != published_followers
                or (pending_follow_reload and _switch_on(updated_followers))
            ):
                for key, default in followers_defaults.items():
                    initial_config.MINE_CONFIG[key] = updated.MINE_CONFIG.get(
                        key, default
                    )
                # The follow list is read again for a channel that left the
                # blacklist in the same save.
                try:
                    applied = (
                        miner.refresh_followers(initial_config.MINE_CONFIG, reload=True)
                        if pending_follow_reload
                        else miner.refresh_followers(initial_config.MINE_CONFIG)
                    )
                except Exception:
                    # It may have turned Followers on and tracked part of the
                    # list before it raised. The retry, which sees the switch
                    # already on, reads the list again for the rest (#604).
                    if _switch_on(updated_followers):
                        pending_follow_reload = True
                    elif _switch_on(live_followers) or _switch_on(published_followers):
                        # Or turned it off and retired the followed channels
                        # before a step raised. The retry may see no change
                        # left to apply, so it looks for them in the other
                        # sources either way.
                        source_recheck_pending = True
                    raise
                # Also when only the miner had it on: an apply that raised
                # may have loaded followed channels before it did.
                followers_turned_off = (
                    _switch_on(live_followers) or _switch_on(published_followers)
                ) and not _switch_on(updated_followers)
                # The settings are applied whatever the follow list did.
                live_followers = updated_followers
                if applied is not False:
                    # Turned on, it loaded the whole list; turned off, there
                    # is nothing to load.
                    pending_follow_reload = False
                elif _switch_on(updated_followers):
                    # The follow list didn't load (turned on, Followers stays
                    # off; reloaded, it keeps what it had), or a followed
                    # channel couldn't be. Kept apart from the settings, which
                    # a later save may set back to what the watcher last
                    # recorded while the miner's switch is still off (#604):
                    # the next reload reads the list again whatever it says.
                    pending_follow_reload = True
            elif pending_follow_reload:
                # A followed channel that left the blacklist.
                if not _switch_on(live_followers) or (
                    miner.refresh_followers(initial_config.MINE_CONFIG, reload=True)
                    is not False
                ):
                    pending_follow_reload = False
            # With what a failed addition may have added: a channel it marked
            # configured that another source loaded stays, as that source's.
            # A pending one listed again is left to the additions above.
            removals = (known_streamers | attempted_streamers | pending_removals) - set(
                updated_streamers
            )
            if removals:
                try:
                    miner.remove_streamers(removals)
                except Exception:
                    # It handled every channel before it raised: those
                    # retired are out of the lists, half-retired or not
                    # (#605). They are no STREAMERS entries any more, so a
                    # save that lists them again adds them anew (one still
                    # tracked for another source is adopted), and the source
                    # recheck their removal asks for runs on the next pass.
                    # Until a call goes through they are asked for again.
                    # A failed addition's entry among them stays attempted,
                    # so its finish_loading below still runs then.
                    known_streamers -= removals
                    pending_removals = removals
                    source_recheck_pending = True
                    raise
            pending_removals = set()
            # One whose addition failed once it was tracked and that another
            # source keeps (Followers adopted it meanwhile) didn't get all
            # of its loading: finished until that goes through.
            left_streamers = attempted_streamers - set(updated_streamers)
            if left_streamers:
                miner.finish_loading(left_streamers)
            # The ones still listed whose addition failed are passed again.
            attempted_streamers &= set(updated_streamers)
            known_streamers = set(updated_streamers) - attempted_streamers
            updated_badges = _settings(updated.MINE_CONFIG, badge_defaults)
            # What the miner was last given: a refresh that raised leaves the
            # failed save's value here while live_badges keeps the last
            # applied one. A save that goes back to that one must still
            # refresh, or the shared value and the miner's switch keep the
            # failed one (#606).
            published_badges = _settings(initial_config.MINE_CONFIG, badge_defaults)
            badges_switched = (
                updated_badges != live_badges or updated_badges != published_badges
            )
            badges_on = _switch_on(updated_badges)
            # Published on but not applied: refresh_badge_drops raised, after
            # it may have switched them on, or the pass raised before calling
            # it, in a category refresh that this pass then runs again anyway.
            badges_turned_off = (
                _switch_on(live_badges) or _switch_on(published_badges)
            ) and not badges_on
            if removals or followers_turned_off or badges_turned_off or unblocked:
                source_recheck_pending = True
            if badges_switched or (badge_channels_unfinished and not badges_on):
                for key, default in badge_defaults.items():
                    initial_config.MINE_CONFIG[key] = updated.MINE_CONFIG.get(
                        key, default
                    )
                if not badges_on:
                    # Before the categories, which may load what it retires.
                    unfinished = miner.refresh_badge_drops(initial_config.MINE_CONFIG)
                    live_badges = updated_badges
                    badge_channels_unfinished = bool(unfinished)
                    if unfinished:
                        # Raised at the end of the pass, as an addition's.
                        loading_errors.extend(unfinished)
                        if addition_error is None:
                            addition_error = unfinished[0]
            changed_streamer_settings = any(
                username in streamer_snapshot
                and updated_streamer_snapshot[username] != streamer_snapshot[username]
                for username in updated_streamer_snapshot
            )

            updated_categories = list(updated.MINE_CONFIG.get("categories", []))
            updated_hot_reload_settings = _settings(
                updated.MINE_CONFIG, hot_reload_mine_defaults
            )
            categories_refreshed = False
            # Also when the live copies differ from the file: a save that
            # reverts a change whose refresh failed must restore them.
            if (
                updated_categories != applied_categories
                or updated_categories != live_categories
                or updated_hot_reload_settings != live_hot_reload_settings
                or updated_hot_reload_settings
                != _settings(initial_config.MINE_CONFIG, hot_reload_mine_defaults)
            ):
                categories_refreshed = True
                live_categories[:] = updated_categories
                for key, default in hot_reload_mine_defaults.items():
                    initial_config.MINE_CONFIG[key] = updated.MINE_CONFIG.get(
                        key, default
                    )
                miner.refresh_categories(initial_config.MINE_CONFIG)
                # Once applied: a refresh that raised is tried again by the
                # next pass, which loads the same file.
                applied_categories = updated_categories
                live_hot_reload_settings = updated_hot_reload_settings
            elif source_recheck_pending and (
                (
                    initial_config.MINE_CONFIG.get("categories_enabled", True) is True
                    and live_categories
                )
                or initial_config.MINE_CONFIG.get("wildcard_categories") is True
                or initial_config.MINE_CONFIG.get("wildcard_quests") is True
            ):
                # A channel that left STREAMERS, Followers or the badge
                # campaigns (or whose source was turned off) may still be
                # live in a mined category. Startup would load it from there,
                # so look again now instead of waiting for the next scheduled
                # refresh.
                miner.refresh_categories(initial_config.MINE_CONFIG)
            if categories_refreshed:
                badge_check_pending = True
            if badges_on and (
                badges_switched or source_recheck_pending or badge_check_pending
            ):
                # Last, so the check sees what the other sources kept. Badge
                # discovery skips a channel another source has loaded, so one
                # those sources just retired may be a badge channel now, as
                # startup would load it.
                miner.refresh_badge_drops(initial_config.MINE_CONFIG, check=True)
            # Run, or nothing to check with the badge campaigns off.
            badge_check_pending = False
            # Once applied: a reload that fails before retries it.
            live_badges = updated_badges

            updated_restart_snapshot = {
                "miner": _freeze(updated.MINER_CONFIG),
                "analytics": _freeze(updated.ANALYTICS_CONFIG),
                "mine": _freeze(
                    {
                        key: value
                        for key, value in updated.MINE_CONFIG.items()
                        if key not in hot_reload_mine_keys
                    }
                ),
            }
            if (
                updated_restart_snapshot != restart_snapshot
                or changed_streamer_settings
            ):
                logger.warning(
                    "Configuration reloaded, but constructor, analytics, "
                    "per-streamer, and non-category mining changes require "
                    "a restart.",
                    extra={"event": Events.CONFIGURATION},
                )
            # An entry whose addition failed counts once the miner tracks
            # it: one never loaded loads with the settings of the save that
            # does load it, so a change before then needs no restart.
            tracked = {
                getattr(streamer, "username", None)
                for streamer in list(getattr(miner, "streamers", None) or ())
            }
            streamer_snapshot = {
                username: snapshot
                for username, snapshot in updated_streamer_snapshot.items()
                if username not in attempted_streamers or username in tracked
            }
            restart_snapshot = updated_restart_snapshot
            # Every refresh an unblock asked for has run.
            pending_unblock = False
            # Every refresh a retired channel asked for has run.
            source_recheck_pending = False
            if addition_error is not None:
                # The next poll loads the same file again and retries it.
                raise addition_error
            digest = getattr(updated, "__loaded_digest__", None) or current_digest
            reload_incomplete = False
            logger.info(
                "Configuration reloaded from %s", path, extra={"emoji": ":repeat:"}
            )
        except Exception as error:
            reload_incomplete = True
            # Each once, in the pass's order: the one raised may be a kept
            # loading error.
            logged: list[Exception] = []
            for failure in [*loading_errors, error]:
                if any(failure is earlier for earlier in logged):
                    continue
                logged.append(failure)
                logger.error(
                    f"Unable to reload configuration: {failure}",
                    extra={"event": Events.CONFIGURATION},
                )


CONFIG_RELOAD_ENV = "TCPM_CONFIG_RELOAD_SECONDS"
DEFAULT_CONFIG_RELOAD_SECONDS = 5.0
# Longer intervals are almost certainly a mistake, and large enough ones make
# time.sleep() raise OverflowError, silently ending the config watcher.
MAX_CONFIG_RELOAD_SECONDS = 24 * 60 * 60


def _config_reload_interval():
    """Read TCPM_CONFIG_RELOAD_SECONDS: seconds between config checks.

    Unset or blank means the default. Values below one second are raised to
    one. Anything that isn't a number up to one day stops startup with a
    RuntimeError, which cli() prints and the Windows app shows in a dialog
    (a SystemExit raised on the Windows app's miner thread would be lost).
    """
    raw = os.environ.get(CONFIG_RELOAD_ENV, "")
    if not raw.strip():
        return DEFAULT_CONFIG_RELOAD_SECONDS
    try:
        interval = float(raw)
    except ValueError:
        interval = math.nan
    if not math.isfinite(interval) or interval > MAX_CONFIG_RELOAD_SECONDS:
        raise RuntimeError(
            f"{CONFIG_RELOAD_ENV} must be a number of seconds up to "
            f"{MAX_CONFIG_RELOAD_SECONDS}, got {raw!r}"
        )
    return max(interval, 1)


def run_config(config, path, on_miner_ready=None):
    from TwitchChannelPointsMiner import TwitchChannelPointsMiner
    from TwitchChannelPointsMiner.classes.Settings import Settings

    interval = _config_reload_interval()
    config.MINE_CONFIG.setdefault("categories", [])
    # A list of its own that mine() reads and the watcher changes in place.
    config.MINE_CONFIG["blacklist"] = _blacklist(config.MINE_CONFIG)
    Settings.config_path = str(path.parent.resolve())
    miner = TwitchChannelPointsMiner(**config.MINER_CONFIG)
    if config.ANALYTICS_CONFIG is not None:
        miner.analytics(**config.ANALYTICS_CONFIG)
    if on_miner_ready is not None:
        # Lets a caller running this off the main thread (e.g. the Windows
        # shell, which can't rely on SIGINT/SIGTERM) reach this miner later
        # to request a graceful shutdown - see TwitchChannelPointsMiner.end().
        on_miner_ready(miner)
    watcher = threading.Thread(
        target=_watch_config,
        args=(path, miner, config, interval),
        name="Configuration watcher",
        daemon=True,
    )
    watcher.start()
    miner.mine(config.STREAMERS, **config.MINE_CONFIG)
    restarting = miner.twitch.restart_requested.is_set()
    if restarting:
        # While the log listener still runs: a claim finished meanwhile
        # notifies, and problems stopping are logged.
        _stop_drop_claims_before_restart(miner)
        _stop_history_before_restart()
        _save_finished_drops_before_restart(miner)
    # Flush queued notifications, such as the forced alert explaining why the
    # miner stopped or is restarting, before the process exits or is replaced.
    miner.queue_listener.stop()
    if restarting:
        restart_process()


def _stop_drop_claims_before_restart(miner):
    """Stop the drop claim threads, and wait for a claim Twitch is still
    answering, before History's journal stops.

    A requested restart skips the miner's worker shutdown, which does this
    otherwise: a claim accepted after the journal stopped would be missing
    from History, and ``os.execv`` would cut off one still being sent.
    """

    twitch = miner.twitch
    # Signalled first: the quest reward-claim thread stops at its next check
    # once the claim workers are told to stop, and is then waited for as the
    # worker shutdown does, before the claims it may have started.
    stop_claims = getattr(twitch, "stop_drop_claim_workers", None)
    try:
        if stop_claims is not None:
            stop_claims()
        reward_claim_thread = getattr(twitch, "watch_reward_claim_thread", None)
        if reward_claim_thread is not None and reward_claim_thread.is_alive():
            reward_claim_thread.join(timeout=60)
            if reward_claim_thread.is_alive():
                logger.warning(
                    "Reward campaign claim thread did not stop before the restart"
                )
        # The campaign sync and the category evaluation send these claims on
        # their own threads too, which the restart doesn't stop: a claim one
        # of them is still sending is finished, and its report rows queued
        # for the claim threads joined below, before History stops.
        wait_for_claim_pass = getattr(twitch, "wait_for_reward_claim_pass", None)
        if wait_for_claim_pass is not None and not wait_for_claim_pass(timeout=60):
            logger.warning(
                "A reward campaign claim was still being sent at the restart"
            )
        # The campaign sync also claims game Drops inline (#589): a claim it
        # is still sending is finished, and recorded, before History stops.
        wait_for_drop_claim = getattr(twitch, "wait_for_drop_claim", None)
        if wait_for_drop_claim is not None and not wait_for_drop_claim(timeout=60):
            logger.warning("A Drop claim was still being sent at the restart")
    except Exception:
        logger.warning(
            "Unable to stop the reward campaign claim thread before restarting",
            exc_info=True,
        )

    join_claims = getattr(twitch, "join_drop_claim_workers", None)
    if join_claims is None:
        return
    try:
        still_running = join_claims(timeout=60)
    except Exception:
        logger.warning(
            "Unable to stop the drop claim threads before restarting", exc_info=True
        )
        return
    if still_running:
        logger.warning(
            "Drop claim threads did not stop before the restart: "
            f"{', '.join(still_running)}"
        )


def _save_finished_drops_before_restart(miner):
    """Save the drops finished since ``run()`` returned, right before exec.

    ``os.execv`` skips the shutdown that saves again once the workers stop,
    and Twitch may no longer list the campaign of a drop finished in between.
    A restart leaves the campaign sync and quest claim threads running, so
    this comes last; a drop they finish later is still saved by the saver,
    unless the exec cuts it off.

    The gist-match evidence of the rows captured since the main loop's last
    pass is taken first (#479): this isn't a signal handler, so it may wait
    for the drop report's lock, which end()'s saves never do.
    """
    sync = getattr(miner, "sync_finished_drop_evidence", None)
    if sync is not None:
        sync()
    save = getattr(miner, "save_finished_drops", None)
    if save is not None:
        save()


def _stop_history_before_restart():
    """Stop History, then end the journal run, before the process is replaced.

    A requested restart skips the miner's worker shutdown, and ``os.execv``
    runs neither ``atexit`` callbacks nor ``finally`` blocks.  The workers
    keep writing records while History finishes its import, so the run ends
    only after it, right before the process is replaced; the next process
    imports what was written meanwhile, ``run_end`` included.
    """

    try:
        from TwitchChannelPointsMiner.history import stop_history, stop_journal

        if stop_history(timeout=120) is False:
            logger.warning("History did not finish importing before the restart")
        stop_journal()
    except Exception:
        logger.warning("Unable to stop History before restarting", exc_info=True)


def restart_process():
    """Replace the current process, preserving frozen executable arguments."""
    if getattr(sys, "frozen", False):
        return os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
    # sys.orig_argv keeps "-m TwitchChannelPointsMiner.runner" (the Docker
    # entrypoint); sys.argv[0] is then the module's file path, and running that
    # as a script puts the package directory on sys.path instead of its
    # parent, so the relaunched process cannot import the package.
    return os.execv(sys.executable, [sys.executable, "-u", *sys.orig_argv[1:]])


def _legacy_runner_stop(message):
    """Stop instead of starting. A legacy run.py is only converted to
    config.py now; it is never run unchanged."""
    raise RuntimeError(
        f"CONFIGURATION UPDATE REQUIRED: {message} See "
        "docs/migration.md#migrating-from-runpy."
    )


def _conversion_failed(runner, config_path, error):
    message = (
        f"Couldn't convert {runner} to {config_path}: {error}. run.py is no "
        "longer run directly: correct it and start again, or write "
        f"{config_path} yourself from config.example.py."
    )
    backup = runner.with_name(runner.name + ".bak")
    if not runner.exists() and backup.exists():
        # The converter had already renamed the original. Put it back, so
        # that correcting the error and starting again converts it again
        # instead of finding neither file and creating a default config.
        try:
            backup.rename(runner)
        except OSError:
            message += (
                f" Your original file is kept as {backup}: rename it back to "
                f"{runner.name} before starting again."
            )
        else:
            message += f" Your original file was restored as {runner}."
    _legacy_runner_stop(message)


def _create_default_config(config_path, template=None):
    """Seed a user-owned configuration from the bundled template."""
    template = DEFAULT_CONFIG_TEMPLATE if template is None else template
    shutil.copyfile(template, config_path)
    try:
        config_path.chmod(0o600)
    except OSError:
        # Some mounted filesystems do not support POSIX permissions.
        pass


def main(argv=None, on_miner_ready=None):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=Path(os.environ.get("TCPM_CONFIG_DIR", DEFAULT_CONFIG_DIR)),
    )
    parser.add_argument("--legacy-runner", type=Path, default=DEFAULT_LEGACY_RUNNER)
    parser.add_argument("--convert-only", action="store_true")
    args = parser.parse_args(argv)
    config_path = args.config_dir / "config.py"
    config = None

    if not args.config_dir.is_dir():
        if args.convert_only:
            parser.error(f"configuration directory does not exist: {args.config_dir}")
        if args.legacy_runner.is_file():
            _legacy_runner_stop(
                f"The config directory {args.config_dir} does not exist. Mount a "
                "persistent config directory there (in Docker, "
                "/usr/src/app/config) and start again: "
                f"{args.legacy_runner} is then converted to config.py "
                "automatically. run.py is no longer run directly."
            )
        _legacy_runner_stop(
            f"The config directory {args.config_dir} does not exist. Create it "
            "(in Docker, mount a persistent directory at /usr/src/app/config) "
            "and start again."
        )

    if not config_path.is_file():
        if not args.legacy_runner.is_file():
            backup = args.legacy_runner.with_name(args.legacy_runner.name + ".bak")
            converted_before = (args.config_dir / ".converted-from-run-py").is_file()
            if backup.is_file() and not converted_before:
                # A failed conversion that couldn't put the original back.
                # Don't hide it behind a fresh default configuration. After
                # a successful conversion the marker stays, so deleting
                # config.py to reset it still creates a default one.
                _legacy_runner_stop(
                    f"{config_path} does not exist and {args.legacy_runner} is "
                    f"missing, but {backup} exists. Rename {backup.name} back "
                    f"to {args.legacy_runner.name} to convert it again, or "
                    "delete the backup to start with a default configuration."
                )
            try:
                _create_default_config(config_path)
            except OSError as error:
                raise RuntimeError(
                    f"Unable to create default configuration {config_path}: {error}"
                ) from error
            print(f"Created default configuration at {config_path}.", flush=True)
            print(
                "Edit it with your Twitch account and mining settings, then "
                "restart the container.",
                flush=True,
            )
            return 0
        if os.environ.get("TCPM_DISABLE_AUTO_CONVERSION") == "1":
            _legacy_runner_stop(
                f"{config_path} does not exist, and automatic conversion of "
                f"{args.legacy_runner} is turned off "
                "(TCPM_DISABLE_AUTO_CONVERSION=1). run.py is no longer run "
                "directly: unset TCPM_DISABLE_AUTO_CONVERSION to convert it, or "
                f"write {config_path} yourself from config.example.py."
            )
        runner_backup = args.legacy_runner.with_name(args.legacy_runner.name + ".bak")
        if runner_backup.exists():
            _legacy_runner_stop(
                f"{config_path} does not exist and {args.legacy_runner} can't be "
                f"converted because {runner_backup} already exists. Move or "
                f"delete {runner_backup.name} and start again."
            )
        existing_backups = set(config_path.parent.glob(f"{config_path.name}.v*.bak"))
        web_config = args.config_dir / WEB_CONFIG_FILENAME
        had_web_config = web_config.is_file()
        try:
            convert_runner(args.legacy_runner, config_path)
            config = _load_config(config_path)
            print(f"Converted {args.legacy_runner} to {config_path}.", flush=True)
        except Exception as error:
            # Loading moves web-config.json aside once it has been applied to
            # config.py. config.py is deleted below, so put the dashboard
            # settings back for the next attempt.
            applied = web_config.with_name(f".{WEB_CONFIG_FILENAME}.migrated.bak")
            if had_web_config and not web_config.exists() and applied.is_file():
                try:
                    applied.rename(web_config)
                except OSError as restore_error:
                    # config.py is deleted below, and the next conversion
                    # ignores this hidden backup, so say where the settings are.
                    print(
                        f"WARNING: Unable to restore the dashboard settings from "
                        f"{applied}: {restore_error}. Rename it back to "
                        f"{web_config.name} before starting again, or those "
                        "settings are lost.",
                        file=sys.stderr,
                        flush=True,
                    )
            # _load_config keeps a schema backup of what it migrated. A
            # leftover one would make the retry refuse to migrate.
            created_backups = (
                set(config_path.parent.glob(f"{config_path.name}.v*.bak"))
                - existing_backups
            )
            for incomplete in (
                config_path,
                args.config_dir / ".converted-from-run-py",
                *created_backups,
            ):
                try:
                    incomplete.unlink(missing_ok=True)
                except OSError:
                    pass
            _conversion_failed(args.legacy_runner, config_path, error)

    if args.legacy_runner.is_file():
        # Only possible when run.py couldn't be renamed (a single-file bind
        # mount or a read-only mount). It is never read again.
        print(
            f"WARNING: {args.legacy_runner} is ignored: settings are read from "
            f"{config_path}. Edit {config_path.name} instead, and remove the "
            f"{args.legacy_runner.name} mount.",
            file=sys.stderr,
            flush=True,
        )
    if args.convert_only:
        return 0
    run_config(config or _load_config(config_path), config_path, on_miner_ready)
    return 0


def cli(argv=None):
    try:
        return main(argv)
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(cli())
