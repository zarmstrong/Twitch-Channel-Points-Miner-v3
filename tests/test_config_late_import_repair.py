"""#363: repair configs an earlier migration left with an import below its use.

The repair runs only after loading config.py raised NameError for one of the
names the migration imports, so a config that starts is never rewritten.
"""

import errno
import logging
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner import config_migration, runner
from TwitchChannelPointsMiner.config_migration import (
    CONFIG_VERSION,
    late_import_repair,
)
from TwitchChannelPointsMiner.runner import _load_config

# What the migration before #327 wrote: the current CONFIG_VERSION, with the
# imports below the LoggerSettings(...) call that uses them.
EARLIER_LATE_IMPORT_OUTPUT = f"""\
CONFIG_VERSION = {CONFIG_VERSION}
from TwitchChannelPointsMiner.logger import LoggerSettings
LOGGER = LoggerSettings(save=False, console_level=logging.INFO, color_palette=ColorPalette())
import os
from TwitchChannelPointsMiner.classes.Settings import Priority
import logging
from TwitchChannelPointsMiner.logger import ColorPalette

MINER_CONFIG = {{"username": "alice", "logger_settings": LOGGER, "priority": [Priority.STREAK]}}
STREAMERS = []
MINE_CONFIG = {{}}
ANALYTICS_CONFIG = None
"""

_TAIL = """\
MINER_CONFIG = {"username": "alice"}
STREAMERS = []
MINE_CONFIG = {}
ANALYTICS_CONFIG = None
"""


def _config(tmp_path, source):
    config = tmp_path / "config.py"
    config.write_text(source, encoding="utf-8")
    return config


def _backup(tmp_path):
    return tmp_path / "config.py.late-imports.bak"


def _warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == runner.logger.name and record.levelno == logging.WARNING
    ]


def test_load_config_repairs_imports_an_earlier_migration_placed_too_late(
    tmp_path, caplog
):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        loaded = _load_config(config)

    assert loaded.LOGGER.console_level == logging.INFO
    repaired = config.read_text(encoding="utf-8")
    # In the order loading needed them, above everything else.
    assert repaired == (
        "import logging\n"
        "from TwitchChannelPointsMiner.logger import ColorPalette\n"
        + EARLIER_LATE_IMPORT_OUTPUT
    )
    assert _backup(tmp_path).read_text(encoding="utf-8") == (EARLIER_LATE_IMPORT_OUTPUT)
    [message] = _warnings(caplog)
    assert "logging, ColorPalette" in message
    assert "ran 3 times" in message
    assert _backup(tmp_path).name in message

    # Fixed for good: the next start loads it as it is.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        assert _load_config(config).LOGGER.console_level == logging.INFO
    assert config.read_text(encoding="utf-8") == repaired
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    "use",
    [
        # A function the config calls while it loads.
        "def make_level():\n    return logging.INFO\nLEVEL = make_level()\n",
        "def outer():\n    return inner()\ndef inner():\n    return logging.INFO\n"
        "LEVEL = outer()\n",
        # A default and a decorator run at the def.
        "def helper(level=logging.INFO):\n    return level\nLEVEL = helper()\n",
        "def deco(function):\n    function.level = logging.INFO\n    return function\n"
        "@deco\ndef f():\n    pass\nLEVEL = f.level\n",
        # A handler that re-raises, and the else and finally blocks of a try.
        "try:\n    LEVEL = logging.INFO\nexcept NameError:\n    raise\n",
        "try:\n    pass\nexcept NameError:\n    pass\nelse:\n    LEVEL = logging.INFO\n",
        "try:\n    pass\nexcept NameError:\n    pass\nfinally:\n    LEVEL = logging.INFO\n",
        # A lambda called on the spot, a generator consumed immediately.
        "LEVEL = (lambda: logging.INFO)()\n",
        "LEVEL = next(level for level in [logging.INFO])\n",
        "LEVEL = list(logging.INFO for _ in (1,))[0]\n",
        # A class body reads the module's name before its own import.
        "class Levels:\n    LEVEL = logging.INFO\n    import logging\n"
        "LEVEL = Levels.LEVEL\n",
    ],
)
def test_load_config_repairs_a_late_import_read_while_loading(tmp_path, use):
    source = f"CONFIG_VERSION = {CONFIG_VERSION}\n{use}import logging\n{_TAIL}"
    config = _config(tmp_path, source)

    loaded = _load_config(config)

    assert loaded.LEVEL == logging.INFO
    assert config.read_text(encoding="utf-8") == "import logging\n" + source


@pytest.mark.skipif(sys.version_info >= (3, 14), reason="annotations are lazy")
def test_load_config_repairs_a_late_import_in_an_eager_annotation(tmp_path):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "def helper(value: logging.INFO = 0):\n    return value\n"
        "LEVEL = helper.__annotations__['value']\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    assert _load_config(config).LEVEL == logging.INFO


@pytest.mark.parametrize(
    "use",
    [
        # Only read when called later, or caught by the config's own fallback.
        "def make_level():\n    return logging.INFO\nHANDLER = make_level\n",
        "try:\n    LEVEL = logging.INFO\nexcept NameError:\n    LEVEL = 30\n",
        "def gen():\n    yield logging.INFO\nLEVELS = gen()\n",
        "class Levels:\n    import logging\n    INFO = logging.INFO\n",
    ],
)
def test_load_config_leaves_a_config_that_starts_unchanged(tmp_path, use):
    source = f"CONFIG_VERSION = {CONFIG_VERSION}\n{use}import logging\n{_TAIL}"
    config = _config(tmp_path, source)

    _load_config(config)

    assert config.read_text(encoding="utf-8") == source
    assert not _backup(tmp_path).exists()


@pytest.mark.parametrize(
    "source",
    [
        # No import of the name at all: the user's own mistake.
        f"LEVEL = logging.INFO\n{_TAIL}",
        # Not a name the migration imports.
        "from TwitchChannelPointsMiner.classes.Settings import Priority\n"
        f"LEVEL = CategorySort.VIEWERS_DESC\n"
        "from TwitchChannelPointsMiner.classes.Settings import CategorySort\n"
        f"{_TAIL}",
        # Imported another way: an alias, from elsewhere, or only in a function.
        f"LEVEL = logging.INFO\nimport logging as logging_module\n{_TAIL}",
        f"LEVEL = ColorPalette()\nfrom mypackage import ColorPalette\n{_TAIL}",
        f"LEVEL = logging.INFO\ndef load():\n    import logging\n{_TAIL}",
        # Bound again in the module, so the import may not be what it reads.
        f"LEVEL = logging.INFO\nimport logging\nlogging = None\n{_TAIL}",
        f"LEVEL = logging.INFO\nimport logging\ndel logging\n{_TAIL}",
        "def set_logging():\n    global logging\n    logging = None\n"
        f"LEVEL = logging.INFO\nimport logging\n{_TAIL}",
    ],
)
def test_load_config_reports_a_name_it_cant_repair(tmp_path, source):
    source = f"CONFIG_VERSION = {CONFIG_VERSION}\n{source}"
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"is used but not defined") as raised:
        _load_config(config)

    assert isinstance(raised.value.__cause__, NameError)
    assert config.read_text(encoding="utf-8") == source
    assert not _backup(tmp_path).exists()


@pytest.mark.parametrize(
    "use",
    [
        # UnboundLocalError: the function binds logging itself.
        "def make_level():\n    level = logging.INFO\n    import logging\n"
        "    return level\nLEVEL = make_level()\n",
        # An enclosing function's binding that isn't set yet.
        "def outer():\n    def inner():\n        return logging.INFO\n"
        "    level = inner()\n    import logging\n    return level\n"
        "LEVEL = outer()\n",
    ],
)
def test_load_config_doesnt_repair_a_functions_own_binding(tmp_path, use):
    source = f"CONFIG_VERSION = {CONFIG_VERSION}\n{use}import logging\n{_TAIL}"
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"is used but not defined"):
        _load_config(config)

    assert config.read_text(encoding="utf-8") == source
    assert not _backup(tmp_path).exists()


def test_load_config_reports_a_later_error_without_saving_the_repair(tmp_path):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\nLEVEL = logging.INFO\n"
        f"SORT = CategorySort.VIEWERS_DESC\nimport logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"CategorySort is used but not defined"):
        _load_config(config)

    assert config.read_text(encoding="utf-8") == source
    assert not _backup(tmp_path).exists()


def test_load_config_doesnt_save_a_repair_of_a_config_missing_settings(tmp_path):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\nLEVEL = logging.INFO\nimport logging\n"
        'MINER_CONFIG = {"username": "alice"}\n'
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"Configuration is missing"):
        _load_config(config)

    assert config.read_text(encoding="utf-8") == source


def test_load_config_starts_from_the_repair_when_it_cant_be_saved(
    tmp_path, monkeypatch, caplog
):
    # A read-only config mount.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)

    def read_only(*args, **kwargs):
        raise PermissionError(13, "Read-only file system")

    monkeypatch.setattr(runner, "write_config", read_only)

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        loaded = _load_config(config)

    assert loaded.LOGGER.console_level == logging.INFO
    assert config.read_text(encoding="utf-8") == EARLIER_LATE_IMPORT_OUTPUT
    [message] = _warnings(caplog)
    assert "couldn't be saved" in message
    assert "Read-only file system" in message


def test_load_config_keeps_a_different_existing_backup(tmp_path, caplog):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    _backup(tmp_path).write_text("# an older backup\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        loaded = _load_config(config)

    assert loaded.LOGGER.console_level == logging.INFO
    assert config.read_text(encoding="utf-8") == EARLIER_LATE_IMPORT_OUTPUT
    assert _backup(tmp_path).read_text(encoding="utf-8") == "# an older backup\n"
    [message] = _warnings(caplog)
    assert "Refusing to overwrite" in message


_REPAIRED_HEADER = (
    "import logging\nfrom TwitchChannelPointsMiner.logger import ColorPalette\n"
)


def _assert_loaded_the_edit(tmp_path, config, loaded, edited, caplog):
    # The edit isn't overwritten, and the miner starts with its settings
    # (the watcher takes the file as loaded), not the ones it replaced.
    assert loaded.MINER_CONFIG["username"] == "bob"
    assert config.read_text(encoding="utf-8") == _REPAIRED_HEADER + edited
    assert _backup(tmp_path).read_text(encoding="utf-8") == edited
    assert list(tmp_path.glob(".config.py.*")) == []
    changed, saved = _warnings(caplog)
    assert "changed while it loaded" in changed
    assert "newer file is loaded" in changed
    assert "kept as" in saved


def test_load_config_loads_an_edit_made_while_it_loaded(tmp_path, monkeypatch, caplog):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    edited = EARLIER_LATE_IMPORT_OUTPUT.replace("alice", "bob")
    exec_config = runner._exec_config

    def edit_while_loading(path, source):
        # The dashboard saves an edit between two loads.
        if "alice" in config.read_text(encoding="utf-8"):
            config.write_text(edited, encoding="utf-8")
        return exec_config(path, source)

    monkeypatch.setattr(runner, "_exec_config", edit_while_loading)

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        loaded = _load_config(config)

    _assert_loaded_the_edit(tmp_path, config, loaded, edited, caplog)


def test_load_config_stops_when_the_file_keeps_changing(tmp_path, monkeypatch):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    exec_config = runner._exec_config
    edits = []

    def edit_while_loading(path, source):
        edits.append(None)
        config.write_text(
            EARLIER_LATE_IMPORT_OUTPUT + f"# edit {len(edits)}\n", encoding="utf-8"
        )
        return exec_config(path, source)

    monkeypatch.setattr(runner, "_exec_config", edit_while_loading)

    with pytest.raises(RuntimeError, match=r"kept changing while it loaded"):
        _load_config(config)

    assert not _backup(tmp_path).exists()


def test_load_config_keeps_the_module_header_first(tmp_path):
    source = (
        "#!/usr/bin/env python\n# -*- coding: utf-8 -*-\n"
        '"""My config."""\nfrom __future__ import annotations\n'
        f"CONFIG_VERSION = {CONFIG_VERSION}\nLEVEL = logging.INFO\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    loaded = _load_config(config)

    assert loaded.LEVEL == logging.INFO
    assert loaded.__doc__ == "My config."
    assert config.read_text(encoding="utf-8").splitlines()[:5] == [
        "#!/usr/bin/env python",
        "# -*- coding: utf-8 -*-",
        '"""My config."""',
        "from __future__ import annotations",
        "import logging",
    ]


def test_load_config_still_raises_a_name_error_from_another_module(
    tmp_path, monkeypatch
):
    helper = tmp_path / "config_helper.py"
    helper.write_text("def level():\n    return logging.INFO\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "config_helper", raising=False)
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\nimport config_helper\n"
        f"LEVEL = config_helper.level()\nimport logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(NameError):
        _load_config(config)

    assert config.read_text(encoding="utf-8") == source


def test_late_import_repair_needs_every_name_repairable():
    source = f"LEVEL = logging.INFO\nimport logging\n{_TAIL}"

    assert late_import_repair(source, ["logging"]).startswith("import logging\n")
    assert late_import_repair(source, ["logging", "ColorPalette"]) is None
    assert late_import_repair(source, ["CategorySort"]) is None


def test_load_config_doesnt_rerun_a_config_for_an_unset_free_variable(tmp_path):
    runs = tmp_path / "runs.txt"
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        f"open({str(runs)!r}, 'a').write('run\\n')\n"
        "def outer():\n    def inner():\n        return logging.INFO\n"
        "    level = inner()\n    logging = None\n    return level\n"
        f"LEVEL = outer()\nimport logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"logging is used but not defined"):
        _load_config(config)

    assert runs.read_text(encoding="utf-8") == "run\n"
    assert config.read_text(encoding="utf-8") == source


def test_load_config_starts_when_the_existing_backup_isnt_utf8(tmp_path, caplog):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    _backup(tmp_path).write_bytes(b"\xff\xfe not utf-8\n")

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        loaded = _load_config(config)

    assert loaded.LOGGER.console_level == logging.INFO
    assert config.read_text(encoding="utf-8") == EARLIER_LATE_IMPORT_OUTPUT
    assert _backup(tmp_path).read_bytes() == b"\xff\xfe not utf-8\n"
    [message] = _warnings(caplog)
    assert "isn't UTF-8" in message


def test_load_config_loads_an_edit_made_while_it_saves(tmp_path, monkeypatch, caplog):
    # An editor that doesn't take the dashboard's lock saves after the first
    # check, while the repaired copy is being written out.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    edited = EARLIER_LATE_IMPORT_OUTPUT.replace("alice", "bob")
    chmod = config_migration.os.chmod

    def edit_then_chmod(target, mode, **kwargs):
        # The repaired copy's temporary file is ready to replace config.py.
        if str(target).endswith(".migrating") and "alice" in config.read_text(
            encoding="utf-8"
        ):
            config.write_text(edited, encoding="utf-8")
        chmod(target, mode, **kwargs)

    monkeypatch.setattr(config_migration.os, "chmod", edit_then_chmod)

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        loaded = _load_config(config)

    _assert_loaded_the_edit(tmp_path, config, loaded, edited, caplog)


def test_write_config_checks_again_before_writing_a_bind_mount_in_place(
    tmp_path, monkeypatch
):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    edited = EARLIER_LATE_IMPORT_OUTPUT.replace("alice", "bob")

    def edit_then_busy(source, target):
        config.write_text(edited, encoding="utf-8")
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(config_migration.os, "replace", edit_then_busy)

    with pytest.raises(config_migration.ConfigChangedError):
        config_migration.write_config(
            config,
            EARLIER_LATE_IMPORT_OUTPUT,
            "import logging\n",
            _backup(tmp_path),
            expected=EARLIER_LATE_IMPORT_OUTPUT,
        )

    assert config.read_text(encoding="utf-8") == edited
    assert not _backup(tmp_path).exists()
    assert list(tmp_path.glob(".config.py.*")) == []


def test_load_config_repeats_a_dotted_import(tmp_path):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\nLISTEN = logging.config.listen\n"
        f"LEVEL = logging.INFO\nimport logging, logging.config\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    loaded = _load_config(config)

    assert loaded.LEVEL == logging.INFO
    assert config.read_text(encoding="utf-8") == (
        "import logging\nimport logging.config\n" + source
    )


def _bind_mounted(monkeypatch, fail_restore):
    # Docker rejects replacing a bind-mounted file; the in-place write then
    # fails part way, for example when the disk fills up. It overwrites the
    # file's first bytes and leaves the rest, as a real partial write does.
    def busy(source, target):
        raise OSError(errno.EBUSY, "Device or resource busy")

    write_in_place = config_migration._write_in_place
    calls = []

    def partial_write(path, data):
        calls.append(data)
        if len(calls) == 1:
            with path.open("r+b") as handle:
                handle.write(data[:13])
            raise OSError(errno.ENOSPC, "No space left on device")
        if fail_restore:
            raise OSError(errno.EIO, "Input/output error")
        write_in_place(path, data)

    monkeypatch.setattr(config_migration.os, "replace", busy)
    monkeypatch.setattr(config_migration, "_write_in_place", partial_write)


# The second one's first 13 bytes end inside a UTF-8 character once the
# repair's import line is written over them.
_ORIGINALS = [
    EARLIER_LATE_IMPORT_OUTPUT,
    "# User: café 🦊\n" + EARLIER_LATE_IMPORT_OUTPUT,
]


@pytest.mark.parametrize("original", _ORIGINALS)
def test_write_config_puts_the_old_text_back_when_an_in_place_write_fails(
    tmp_path, monkeypatch, original
):
    config = _config(tmp_path, original)
    _bind_mounted(monkeypatch, fail_restore=False)

    with pytest.raises(OSError):
        config_migration.write_config(
            config, original, "import logging\n" + original, _backup(tmp_path)
        )

    assert config.read_text(encoding="utf-8") == original
    assert not _backup(tmp_path).exists()


@pytest.mark.parametrize("original", _ORIGINALS)
def test_write_config_keeps_the_backup_when_the_old_text_cant_be_put_back(
    tmp_path, monkeypatch, original
):
    config = _config(tmp_path, original)
    _bind_mounted(monkeypatch, fail_restore=True)

    with pytest.raises(config_migration.ConfigDamagedError, match="partly written"):
        config_migration.write_config(
            config, original, "import logging\n" + original, _backup(tmp_path)
        )

    assert _backup(tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("fail_restore", [False, True])
def test_load_config_doesnt_write_a_bind_mounted_file_in_place(
    tmp_path, monkeypatch, caplog, fail_restore
):
    # A write there that fails part way could leave config.py damaged, with
    # only an older versioned backup for the next load to recover from.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    _bind_mounted(monkeypatch, fail_restore)

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        loaded = _load_config(config)

    assert loaded.LOGGER.console_level == logging.INFO
    assert config.read_text(encoding="utf-8") == EARLIER_LATE_IMPORT_OUTPUT
    assert not _backup(tmp_path).exists()
    assert list(tmp_path.glob(".config.py.*")) == []
    [message] = _warnings(caplog)
    assert "couldn't be saved" in message
    assert "Device or resource busy" in message


def test_load_config_repairs_a_class_body_whose_method_captures_the_name(tmp_path):
    # The class code lists logging as a free variable for its method, but the
    # class body's own lookup goes to the module.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "def outer():\n"
        "    logging = 'closure value'\n"
        "    class Levels:\n"
        "        LEVEL = logging.INFO\n"
        "        import logging\n"
        "        def captured(self):\n"
        "            return logging\n"
        "    return Levels\n"
        f"LEVEL = outer().LEVEL\nimport logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(NameError):
        exec(source, {})
    loaded = _load_config(config)

    assert loaded.LEVEL == logging.INFO
    assert config.read_text(encoding="utf-8") == "import logging\n" + source


def test_load_config_loads_an_edit_made_while_a_save_fails(
    tmp_path, monkeypatch, caplog
):
    # A read-only mount, edited from the host while the repair is saved.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    edited = EARLIER_LATE_IMPORT_OUTPUT.replace("alice", "bob")

    def edit_then_fail(*args, **kwargs):
        if "alice" in config.read_text(encoding="utf-8"):
            config.write_text(edited, encoding="utf-8")
        raise PermissionError(13, "Read-only file system")

    monkeypatch.setattr(runner, "write_config", edit_then_fail)

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        loaded = _load_config(config)

    assert loaded.MINER_CONFIG["username"] == "bob"
    assert config.read_text(encoding="utf-8") == edited
    changed, unsaved = _warnings(caplog)
    assert "changed while it loaded" in changed
    assert "couldn't be saved" in unsaved


def test_write_config_doesnt_put_the_old_text_over_an_edit(tmp_path, monkeypatch):
    # The in-place write fails, and an editor has saved by the time it does.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    edited = EARLIER_LATE_IMPORT_OUTPUT.replace("alice", "bob")

    def busy(source, target):
        raise OSError(errno.EBUSY, "Device or resource busy")

    write_in_place = config_migration._write_in_place
    calls = []

    def edited_then_fail(path, text):
        calls.append(text)
        if len(calls) > 1:
            return write_in_place(path, text)
        path.write_text(edited, encoding="utf-8")
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(config_migration.os, "replace", busy)
    monkeypatch.setattr(config_migration, "_write_in_place", edited_then_fail)

    with pytest.raises(OSError):
        config_migration.write_config(
            config, EARLIER_LATE_IMPORT_OUTPUT, "import logging\n", _backup(tmp_path)
        )

    assert config.read_text(encoding="utf-8") == edited
    assert _backup(tmp_path).read_text(encoding="utf-8") == (EARLIER_LATE_IMPORT_OUTPUT)


def test_load_config_releases_the_failed_run_before_running_again(tmp_path):
    # The config takes a lock its first run still held when the retry ran.
    lock = tmp_path / "config.lock"
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "import os\n"
        "class Lock:\n"
        f"    path = {str(lock)!r}\n"
        "    def __init__(self):\n"
        "        if os.path.exists(self.path):\n"
        "            raise RuntimeError('already locked')\n"
        "        open(self.path, 'w').close()\n"
        "    def __del__(self):\n"
        "        if os.path.exists(self.path):\n"
        "            os.remove(self.path)\n"
        "LOCK = Lock()\n"
        f"LEVEL = logging.INFO\nimport logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    loaded = _load_config(config)

    assert loaded.LEVEL == logging.INFO
    del loaded


def test_load_config_releases_the_discarded_run_before_loading_an_edit(
    tmp_path, monkeypatch
):
    lock = tmp_path / "config.lock"
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "import os\n"
        "class Lock:\n"
        f"    path = {str(lock)!r}\n"
        "    def __init__(self):\n"
        "        if os.path.exists(self.path):\n"
        "            raise RuntimeError('already locked')\n"
        "        open(self.path, 'w').close()\n"
        "    def __del__(self):\n"
        "        if os.path.exists(self.path):\n"
        "            os.remove(self.path)\n"
        "LOCK = Lock()\n"
        f"LEVEL = logging.INFO\nimport logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)
    edited = source.replace("alice", "bob")
    exec_config = runner._exec_config

    def edit_while_loading(path, source):
        if "alice" in config.read_text(encoding="utf-8"):
            config.write_text(edited, encoding="utf-8")
        return exec_config(path, source)

    monkeypatch.setattr(runner, "_exec_config", edit_while_loading)

    loaded = _load_config(config)

    assert loaded.MINER_CONFIG["username"] == "bob"
    del loaded


def test_write_config_keeps_the_damage_error_when_cleanup_fails(tmp_path, monkeypatch):
    # The mount turns read-only after the partial write, so removing the
    # temporary file fails too.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    _bind_mounted(monkeypatch, fail_restore=True)
    unlink = config_migration.Path.unlink

    def read_only_unlink(self, *args, **kwargs):
        if self.name.endswith(".migrating"):
            raise OSError(errno.EROFS, "Read-only file system")
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(config_migration.Path, "unlink", read_only_unlink)

    with pytest.raises(config_migration.ConfigDamagedError):
        config_migration.write_config(
            config,
            EARLIER_LATE_IMPORT_OUTPUT,
            "import logging\n" + EARLIER_LATE_IMPORT_OUTPUT,
            _backup(tmp_path),
        )


def test_a_repaired_config_still_takes_the_next_schema_upgrade(tmp_path, monkeypatch):
    # The upgrade keeps the repaired file as config.py.v<N>.bak. The repair's
    # own backup used to take that name, so the upgrade refused to start.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    _load_config(config)
    repaired = config.read_text(encoding="utf-8")
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    assert config_migration.migrate_config(config) is True

    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    assert upgrade_backup.read_text(encoding="utf-8") == repaired
    assert _backup(tmp_path).read_text(encoding="utf-8") == (EARLIER_LATE_IMPORT_OUTPUT)


def test_load_config_doesnt_repair_a_name_a_wildcard_import_may_bind(
    tmp_path, monkeypatch
):
    # Moving the wildcard above the use is what would fix this config: its
    # logging is the one it means, not the standard library's.
    settings = tmp_path / "late_import_wildcard_settings.py"
    settings.write_text(
        "from types import SimpleNamespace\nlogging = SimpleNamespace(INFO=47)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "late_import_wildcard_settings", raising=False)
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\nLEVEL = logging.INFO\n"
        f"from late_import_wildcard_settings import *\nimport logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"logging is used but not defined"):
        _load_config(config)

    assert config.read_text(encoding="utf-8") == source
    assert not _backup(tmp_path).exists()


_WITH_PASSWORD = EARLIER_LATE_IMPORT_OUTPUT.replace(
    '"username": "alice"', '"username": "alice", "password": "secret"'
)


def test_a_repaired_config_without_its_password_takes_the_next_schema_upgrade(
    tmp_path, monkeypatch
):
    # Removing the password at this version keeps config.py.v<N>.bak. After
    # the repair it no longer matched config.py, so the upgrade refused it.
    config = _config(tmp_path, _WITH_PASSWORD)
    _load_config(config)
    repaired = config.read_text(encoding="utf-8")
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    assert upgrade_backup.read_text(encoding="utf-8") == repaired
    # The text the repair replaced, without the password, is kept once.
    replaced = _backup(tmp_path).read_text(encoding="utf-8")
    assert "secret" not in replaced
    assert repaired != replaced and repaired.endswith(replaced)
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    assert config_migration.migrate_config(config) is True

    assert upgrade_backup.read_text(encoding="utf-8") == repaired


def test_a_repaired_config_without_its_password_can_be_recovered(tmp_path):
    config = _config(tmp_path, _WITH_PASSWORD)
    _load_config(config)
    repaired = config.read_text(encoding="utf-8")
    config.write_text("MINER_CONFIG = {\n", encoding="utf-8")

    _load_config(config)

    assert config.read_text(encoding="utf-8") == repaired


def _fill_disk_on_backup_update(monkeypatch):
    # The disk fills up after config.py is saved.
    replace = config_migration.os.replace

    def full_disk(source, target):
        if str(source).endswith(".updating"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return replace(source, target)

    monkeypatch.setattr(config_migration.os, "replace", full_disk)


def _repair_with_a_failed_backup_update(tmp_path, monkeypatch, caplog):
    config = _config(tmp_path, _WITH_PASSWORD)
    _fill_disk_on_backup_update(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        _load_config(config)
    monkeypatch.undo()
    return config


def test_the_repair_keeps_a_current_version_backup_it_cant_update(
    tmp_path, monkeypatch, caplog
):
    config = _repair_with_a_failed_backup_update(tmp_path, monkeypatch, caplog)
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"

    assert config.read_text(encoding="utf-8").startswith("import logging\n")
    assert list(tmp_path.glob(".config.py.*")) == []
    replaced = _backup(tmp_path).read_text(encoding="utf-8")
    assert "secret" not in replaced
    assert upgrade_backup.read_text(encoding="utf-8") == replaced
    assert upgrade_backup.name in _warnings(caplog)[-1]


def test_a_backup_that_cant_be_checked_isnt_updated(tmp_path, monkeypatch):
    # Path.is_symlink() and is_file() raise on Python 3.11-3.13 when the
    # folder can't be searched. The repair has saved config.py by then, so
    # the runner mustn't report it as unsaved.
    config = _config(tmp_path, "new\n")
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    upgrade_backup.write_text("old\n", encoding="utf-8")
    checks = {"is_symlink": Path.is_symlink, "is_file": Path.is_file}

    for name, check in checks.items():

        def unsearchable(self, check=check):
            if self == upgrade_backup:
                raise PermissionError(errno.EACCES, "Permission denied")
            return check(self)

        with monkeypatch.context() as patched:
            patched.setattr(Path, name, unsearchable)
            result = config_migration.update_current_version_backup(
                config, "old\n", "new\n"
            )

        assert result is None
        assert upgrade_backup.read_text(encoding="utf-8") == "old\n"


def test_a_config_whose_backup_update_failed_can_be_recovered(
    tmp_path, monkeypatch, caplog
):
    # The backup recovery uses used to be deleted, so a config that stopped
    # parsing later couldn't be rebuilt from it.
    config = _repair_with_a_failed_backup_update(tmp_path, monkeypatch, caplog)
    repaired = config.read_text(encoding="utf-8")
    config.write_text("MINER_CONFIG = {\n", encoding="utf-8")

    _load_config(config)

    # Recovered from the text before the repair, then repaired again.
    assert config.read_text(encoding="utf-8") == repaired
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    assert upgrade_backup.read_text(encoding="utf-8") == repaired


def test_a_config_whose_backup_update_failed_takes_the_next_schema_upgrade(
    tmp_path, monkeypatch, caplog
):
    config = _repair_with_a_failed_backup_update(tmp_path, monkeypatch, caplog)
    repaired = config.read_text(encoding="utf-8")
    replaced = _backup(tmp_path).read_text(encoding="utf-8")
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    assert config_migration.migrate_config(config) is True

    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    assert upgrade_backup.read_text(encoding="utf-8") == repaired
    assert _backup(tmp_path).read_text(encoding="utf-8") == replaced


@pytest.mark.parametrize("late_imports", ["missing", "other-text", "symlink"])
def test_the_schema_upgrade_refuses_a_stale_backup_kept_nowhere_else(
    tmp_path, monkeypatch, caplog, late_imports
):
    config = _repair_with_a_failed_backup_update(tmp_path, monkeypatch, caplog)
    repaired = config.read_text(encoding="utf-8")
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    stale = upgrade_backup.read_text(encoding="utf-8")
    kept = _backup(tmp_path)
    kept.unlink()
    if late_imports == "other-text":
        kept.write_text(stale.replace("alice", "bob"), encoding="utf-8")
    elif late_imports == "symlink":
        target = tmp_path / "elsewhere.py"
        target.write_text(stale, encoding="utf-8")
        try:
            kept.symlink_to(target)
        except OSError:
            pytest.skip("symlinks aren't available")
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    with pytest.raises(config_migration.ConfigMigrationError, match="Refusing"):
        config_migration.migrate_config(config)

    assert config.read_text(encoding="utf-8") == repaired
    assert upgrade_backup.read_text(encoding="utf-8") == stale


@pytest.mark.parametrize("failing", [".updating", ".migrating"])
def test_a_failed_schema_upgrade_keeps_the_backup_recovery_needs(
    tmp_path, monkeypatch, caplog, failing
):
    # The disk is full during the upgrade: either replacing the stale backup
    # or saving the upgraded config.py fails.
    config = _repair_with_a_failed_backup_update(tmp_path, monkeypatch, caplog)
    repaired = config.read_text(encoding="utf-8")
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    stale = upgrade_backup.read_text(encoding="utf-8")
    replace = config_migration.os.replace

    def full_disk(source, target):
        if str(source).endswith(failing):
            raise OSError(errno.ENOSPC, "No space left on device")
        return replace(source, target)

    monkeypatch.setattr(config_migration.os, "replace", full_disk)
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    with pytest.raises(OSError):
        config_migration.migrate_config(config)

    assert config.read_text(encoding="utf-8") == repaired
    assert list(tmp_path.glob(".config.py*")) == []
    # Either still the text before the repair, or already config.py's.
    expected = stale if failing == ".updating" else repaired
    assert upgrade_backup.read_text(encoding="utf-8") == expected
    monkeypatch.undo()
    config.write_text("MINER_CONFIG = {\n", encoding="utf-8")

    _load_config(config)

    assert config.read_text(encoding="utf-8") == repaired


def _blocks(call):
    finished = threading.Event()
    result = []

    def run():
        result.append(call())
        finished.set()

    threading.Thread(target=run, daemon=True).start()
    return not finished.wait(5), result


@pytest.mark.skipif(not hasattr(config_migration.os, "mkfifo"), reason="no FIFOs")
def test_backups_that_arent_regular_files_arent_opened(tmp_path, monkeypatch):
    # Opening a FIFO with no writer blocks: the upgrade would hang holding the
    # config lock.
    config = _config(tmp_path, "import logging\n" + EARLIER_LATE_IMPORT_OUTPUT)
    config_migration.os.mkfifo(_backup(tmp_path))
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    blocked, result = _blocks(lambda: config_migration.migrate_config(config))

    assert not blocked and result == [True]
    monkeypatch.undo()
    current = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    current.unlink()
    config_migration.os.mkfifo(current)

    blocked, result = _blocks(
        lambda: config_migration.update_current_version_backup(config, "old", "new")
    )

    assert not blocked and result == [None]


def test_no_backup_keeps_a_password_a_config_names_twice(tmp_path, monkeypatch, caplog):
    # A dict can name a key twice. Removing one entry left the other in
    # config.py and in a versioned backup kept after a failed update.
    twice = _WITH_PASSWORD.replace(
        '"password": "secret"', '"password": "secret", "password": "again"'
    )
    config = _config(tmp_path, twice)
    _fill_disk_on_backup_update(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        _load_config(config)
    monkeypatch.undo()
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"

    for path in (config, upgrade_backup, _backup(tmp_path)):
        assert "password" not in path.read_text(encoding="utf-8"), path.name

    # Recovery and the next schema upgrade still find no password to keep.
    config.write_text("MINER_CONFIG = {\n", encoding="utf-8")
    _load_config(config)
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)
    assert config_migration.migrate_config(config) is True

    for path in tmp_path.glob("config.py*"):
        assert "password" not in path.read_text(encoding="utf-8"), path.name


def test_a_stale_backup_an_earlier_release_left_a_password_in_is_replaced(
    tmp_path, monkeypatch
):
    # Earlier releases took out one entry per removal, so the versioned
    # backup can keep a second password the late-imports backup lost.
    config = _config(tmp_path, "import logging\n" + EARLIER_LATE_IMPORT_OUTPUT)
    _backup(tmp_path).write_text(EARLIER_LATE_IMPORT_OUTPUT, encoding="utf-8")
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    upgrade_backup.write_text(
        EARLIER_LATE_IMPORT_OUTPUT.replace(
            '"username": "alice"', '"username": "alice", "password": "again"'
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    assert config_migration.migrate_config(config) is True

    assert "password" not in upgrade_backup.read_text(encoding="utf-8")


def test_an_interrupted_earlier_release_backup_doesnt_block_the_migration(
    tmp_path,
):
    # An earlier release wrote the backup with one of two passwords removed,
    # then stopped before saving config.py. There's no late-imports backup.
    twice = _WITH_PASSWORD.replace(
        '"password": "secret"', '"password": "secret", "password": "again"'
    )
    config = _config(tmp_path, twice)
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    upgrade_backup.write_text(
        _WITH_PASSWORD.replace('"secret"', '"again"'), encoding="utf-8"
    )

    assert config_migration.migrate_config(config) is True

    assert "password" not in config.read_text(encoding="utf-8")
    assert "password" not in upgrade_backup.read_text(encoding="utf-8")


def test_an_unreadable_late_imports_backup_doesnt_stop_a_migration(
    tmp_path, monkeypatch
):
    # Python before 3.14 raises from is_file() and is_symlink() on EACCES.
    config = _config(tmp_path, "import logging\n" + EARLIER_LATE_IMPORT_OUTPUT)
    kept = _backup(tmp_path)
    is_symlink = config_migration.Path.is_symlink

    def denied(self):
        if self == kept:
            raise PermissionError(errno.EACCES, "Permission denied")
        return is_symlink(self)

    monkeypatch.setattr(config_migration.Path, "is_symlink", denied)
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    assert config_migration.migrate_config(config) is True


def test_a_failed_backup_update_leaves_no_read_only_temporary_file(
    tmp_path, monkeypatch
):
    # Windows won't delete a read-only file, and copystat copies the backup's
    # read-only flag onto the temporary file.
    backup = tmp_path / "config.py.v1.bak"
    backup.write_text("old\n", encoding="utf-8")
    backup.chmod(0o444)
    unlink = config_migration.Path.unlink

    def windows_unlink(self, *args, **kwargs):
        if self.exists() and not self.stat().st_mode & 0o200:
            raise PermissionError(errno.EACCES, "Access is denied")
        return unlink(self, *args, **kwargs)

    def replace_denied(source, target):
        raise PermissionError(errno.EACCES, "Access is denied")

    monkeypatch.setattr(config_migration.Path, "unlink", windows_unlink)
    monkeypatch.setattr(config_migration.os, "replace", replace_denied)

    with pytest.raises(PermissionError):
        config_migration._replace_text(backup, "new\n", expected="old\n")

    assert [path.name for path in tmp_path.iterdir()] == [backup.name]
    assert backup.read_text(encoding="utf-8") == "old\n"


def test_the_schema_upgrade_keeps_a_stale_backup_saved_while_it_replaces_it(
    tmp_path, monkeypatch, caplog
):
    config = _repair_with_a_failed_backup_update(tmp_path, monkeypatch, caplog)
    repaired = config.read_text(encoding="utf-8")
    upgrade_backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    copystat = config_migration.shutil.copystat

    def save_during_replacement(source, target):
        copystat(source, target)
        if str(target).endswith(".updating"):
            upgrade_backup.write_text("# saved meanwhile\n", encoding="utf-8")

    monkeypatch.setattr(config_migration.shutil, "copystat", save_during_replacement)
    monkeypatch.setattr(config_migration, "CONFIG_VERSION", CONFIG_VERSION + 1)

    with pytest.raises(config_migration.ConfigChangedError):
        config_migration.migrate_config(config)

    assert upgrade_backup.read_text(encoding="utf-8") == "# saved meanwhile\n"
    assert config.read_text(encoding="utf-8") == repaired
    assert list(tmp_path.glob(".config.py*")) == []


def test_write_config_leaves_a_backup_another_writer_made_meanwhile(
    tmp_path, monkeypatch
):
    # The backup appears after write_config saw no file there.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    backup = tmp_path / "config.py.v1.bak"
    backup.write_text("# someone else's\n", encoding="utf-8")
    exists = config_migration.Path.exists

    def not_yet(self, *args, **kwargs):
        return False if self == backup else exists(self, *args, **kwargs)

    monkeypatch.setattr(config_migration.Path, "exists", not_yet)

    with pytest.raises(FileExistsError):
        config_migration.write_config(
            config, EARLIER_LATE_IMPORT_OUTPUT, "import logging\n", backup
        )

    monkeypatch.undo()
    assert backup.read_text(encoding="utf-8") == "# someone else's\n"
    assert config.read_text(encoding="utf-8") == EARLIER_LATE_IMPORT_OUTPUT


def test_write_config_removes_a_backup_it_couldnt_finish(tmp_path, monkeypatch):
    # A partly written backup would make every later attempt refuse it.
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    backup = tmp_path / "config.py.v1.bak"

    def copystat_fails(source, target):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(config_migration.shutil, "copystat", copystat_fails)

    with pytest.raises(OSError):
        config_migration.write_config(
            config, EARLIER_LATE_IMPORT_OUTPUT, "import logging\n", backup
        )

    assert not backup.exists()
    assert config.read_text(encoding="utf-8") == EARLIER_LATE_IMPORT_OUTPUT


@pytest.mark.parametrize("kind", ["other-text", "symlink"])
def test_the_repair_keeps_a_current_version_backup_it_didnt_replace(tmp_path, kind):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    backup = tmp_path / f"config.py.v{CONFIG_VERSION}.bak"
    other = EARLIER_LATE_IMPORT_OUTPUT.replace("alice", "bob")
    if kind == "symlink":
        target = tmp_path / "elsewhere.py"
        target.write_text(EARLIER_LATE_IMPORT_OUTPUT, encoding="utf-8")
        try:
            backup.symlink_to(target)
        except OSError:
            pytest.skip("symlinks aren't available")
    else:
        backup.write_text(other, encoding="utf-8")

    _load_config(config)

    assert config.read_text(encoding="utf-8").startswith("import logging\n")
    if kind == "symlink":
        assert backup.is_symlink()
        assert target.read_text(encoding="utf-8") == EARLIER_LATE_IMPORT_OUTPUT
    else:
        assert backup.read_text(encoding="utf-8") == other


def test_load_config_reports_a_config_removed_while_a_save_fails(tmp_path, monkeypatch):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)

    def remove_then_fail(*args, **kwargs):
        config.unlink()
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(runner, "write_config", remove_then_fail)

    with pytest.raises(RuntimeError, match="Unable to migrate configuration"):
        _load_config(config)


def test_the_watcher_doesnt_run_a_config_again_for_the_repair_it_saved(
    tmp_path, monkeypatch
):
    runs = tmp_path / "runs.txt"
    count = f"open({str(runs)!r}, 'a').write('run\\n')\n"
    working = f"CONFIG_VERSION = {CONFIG_VERSION}\n{count}{_TAIL}"
    broken = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n{count}LEVEL = logging.INFO\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, working)
    initial = _load_config(config)
    miner = SimpleNamespace(
        running=True,
        ws_pool=object(),
        add_streamers=lambda _items: None,
        remove_streamers=lambda _items: None,
        refresh_categories=lambda _config: None,
    )
    polls = []

    def poll(_interval):
        polls.append(None)
        if len(polls) == 1:
            config.write_text(broken, encoding="utf-8")
        elif len(polls) == 5:
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", poll)

    runner._watch_config(config, miner, initial, 1)

    # Once at startup, then the edit's failed run and its repaired run.
    assert runs.read_text(encoding="utf-8").count("run") == 3
    assert config.read_text(encoding="utf-8") == "import logging\n" + broken


def test_the_watcher_loads_an_edit_saved_right_after_its_repair(tmp_path, monkeypatch):
    working = f"CONFIG_VERSION = {CONFIG_VERSION}\n{_TAIL}"
    broken = f"CONFIG_VERSION = {CONFIG_VERSION}\nLEVEL = logging.INFO\n"
    broken += f"import logging\n{_TAIL}"
    # The dashboard adds a streamer once the watcher's repair is saved.
    edited = ("import logging\n" + broken).replace(
        "STREAMERS = []", 'STREAMERS = ["two"]'
    )
    config = _config(tmp_path, working)
    initial = _load_config(config)
    added = []
    miner = SimpleNamespace(
        running=True,
        ws_pool=object(),
        add_streamers=added.extend,
        remove_streamers=lambda _items: None,
        refresh_categories=lambda _config: None,
    )
    write_config = runner.write_config

    def save_then_edit(*args, **kwargs):
        written = write_config(*args, **kwargs)
        config.write_text(edited, encoding="utf-8")
        return written

    monkeypatch.setattr(runner, "write_config", save_then_edit)
    polls = []

    def poll(_interval):
        polls.append(None)
        if len(polls) == 1:
            config.write_text(broken, encoding="utf-8")
        elif len(polls) == 4:
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", poll)

    runner._watch_config(config, miner, initial, 1)

    assert added == ["two"]


@pytest.mark.parametrize(
    "binding",
    [
        "logging = SimpleNamespace(INFO=47)",
        "import mylogging as logging",
        "def logging():\n        pass",
    ],
)
def test_load_config_doesnt_repair_a_name_a_class_binds_itself(tmp_path, binding):
    # The class means its own logging, bound below the use: a module import
    # would make the class read a different object than it binds.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "from types import SimpleNamespace\n"
        f"class Levels:\n    LEVEL = logging.INFO\n    {binding}\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"logging is used but not defined"):
        _load_config(config)

    assert config.read_text(encoding="utf-8") == source
    assert not _backup(tmp_path).exists()


def test_the_watcher_doesnt_run_again_an_edit_it_loaded_during_a_repair(
    tmp_path, monkeypatch
):
    # An edit saved while a broken config loads is loaded instead; it needs
    # no repair, and the next poll mustn't take it for another edit.
    runs = tmp_path / "runs.txt"
    count = f"open({str(runs)!r}, 'a').write('run\\n')\n"
    working = f"CONFIG_VERSION = {CONFIG_VERSION}\n{count}{_TAIL}"
    broken = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n{count}LEVEL = logging.INFO\n"
        f"import logging\n{_TAIL}"
    )
    edited = working.replace("alice", "bob")
    config = _config(tmp_path, working)
    initial = _load_config(config)
    miner = SimpleNamespace(
        running=True,
        ws_pool=object(),
        add_streamers=lambda _items: None,
        remove_streamers=lambda _items: None,
        refresh_categories=lambda _config: None,
    )
    exec_config = runner._exec_config

    def edit_while_loading(path, source):
        if "LEVEL" in config.read_text(encoding="utf-8"):
            config.write_text(edited, encoding="utf-8")
        return exec_config(path, source)

    monkeypatch.setattr(runner, "_exec_config", edit_while_loading)
    polls = []

    def poll(_interval):
        polls.append(None)
        if len(polls) == 1:
            config.write_text(broken, encoding="utf-8")
        elif len(polls) == 5:
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", poll)

    runner._watch_config(config, miner, initial, 1)

    # Startup, the broken file's failed and repaired runs, then the edit once.
    assert runs.read_text(encoding="utf-8").count("run") == 4
    assert config.read_text(encoding="utf-8") == edited


@pytest.mark.parametrize(
    "unrelated",
    [
        "def never_called():\n    class Unrelated:\n        logging = None\n",
        "class Unrelated:\n    logging = None\n",
        # A class whose own comprehension reads the module's name: it doesn't
        # look in the class namespace.
        "class Levels:\n    LEVELS = [logging.INFO for _ in (1,)]\n"
        "    logging = None\n",
    ],
)
def test_load_config_repairs_despite_a_class_that_binds_the_name_elsewhere(
    tmp_path, unrelated
):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\nLEVEL = logging.INFO\n{unrelated}"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    assert _load_config(config).LEVEL == logging.INFO
    assert config.read_text(encoding="utf-8") == "import logging\n" + source


def test_load_config_checks_only_the_class_whose_lookup_failed(tmp_path):
    # Two classes named alike: the decorated one fails, the other binds
    # logging itself but never reads it.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "def keep(cls):\n    return cls\n"
        "class Levels:\n    logging = None\n"
        "@keep\nclass Levels:\n    LEVEL = logging.INFO\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    assert _load_config(config).Levels.LEVEL == logging.INFO


def test_the_watcher_loads_an_edit_saved_between_startup_and_its_start(
    tmp_path, monkeypatch
):
    broken = f"CONFIG_VERSION = {CONFIG_VERSION}\nLEVEL = logging.INFO\n"
    broken += f"import logging\n{_TAIL}"
    config = _config(tmp_path, broken)
    initial = _load_config(config)
    # The user adds a streamer after startup saved the repair, before the
    # watcher thread takes its first look at the file.
    config.write_text(
        ("import logging\n" + broken).replace("STREAMERS = []", 'STREAMERS = ["two"]'),
        encoding="utf-8",
    )
    added = []
    miner = SimpleNamespace(
        running=True,
        ws_pool=object(),
        add_streamers=added.extend,
        remove_streamers=lambda _items: None,
        refresh_categories=lambda _config: None,
    )
    polls = []

    def poll(_interval):
        polls.append(None)
        if len(polls) == 3:
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", poll)

    runner._watch_config(config, miner, initial, 1)

    assert added == ["two"]


def test_load_config_repairs_two_names_a_class_reads(tmp_path):
    # The first repair moves the class down a line; the second lookup's line
    # still has to find it in the original file.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "class Levels:\n    INFO = logging.INFO\n    PALETTE = ColorPalette()\n"
        "import logging\nfrom TwitchChannelPointsMiner.logger import ColorPalette\n"
        f"{_TAIL}"
    )
    config = _config(tmp_path, source)

    assert _load_config(config).Levels.INFO == logging.INFO
    assert config.read_text(encoding="utf-8") == (
        "import logging\nfrom TwitchChannelPointsMiner.logger import ColorPalette\n"
        + source
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type statements are 3.12+")
def test_load_config_doesnt_repair_a_type_alias_a_class_binds_itself(tmp_path):
    # The alias's scope looks in the class namespace first.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "from types import SimpleNamespace\n"
        "class Levels:\n    type Alias = logging.INFO\n"
        "    LEVEL = Alias.__value__\n    logging = SimpleNamespace(INFO=47)\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"logging is used but not defined"):
        _load_config(config)

    assert config.read_text(encoding="utf-8") == source


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type statements are 3.12+")
def test_load_config_repairs_a_type_alias_in_a_class(tmp_path):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "class Levels:\n    type Alias = logging.INFO\n"
        "    LEVEL = Alias.__value__\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    assert _load_config(config).Levels.LEVEL == logging.INFO


def test_load_config_checks_the_class_a_nested_class_header_runs_in(tmp_path):
    # Inner's bases run in Outer's body, so Inner's own logging doesn't count.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "class Outer:\n    class Inner(logging.Filter):\n        logging = None\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    assert issubclass(_load_config(config).Outer.Inner, logging.Filter)


def test_load_config_refuses_when_the_class_a_header_runs_in_binds_it(tmp_path):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "class Outer:\n    class Inner(logging.Filter):\n        pass\n"
        f"    logging = None\nimport logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"logging is used but not defined"):
        _load_config(config)


def test_the_watcher_loads_an_edit_to_a_bind_mounted_file_it_couldnt_repair(
    tmp_path, monkeypatch
):
    config = _config(tmp_path, EARLIER_LATE_IMPORT_OUTPUT)
    _bind_mounted(monkeypatch, fail_restore=True)
    initial = _load_config(config)
    monkeypatch.undo()
    loads = []
    miner = SimpleNamespace(running=True, ws_pool=object())

    def load(path):
        loads.append(path)
        miner.running = False

    monkeypatch.setattr(runner, "_load_config", load)
    polls = []

    def poll(_interval):
        polls.append(None)
        if len(polls) == 1:
            # The user moves the import as the warning says.
            config.write_text(
                "import logging\n" + EARLIER_LATE_IMPORT_OUTPUT, encoding="utf-8"
            )
        elif len(polls) == 3:
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", poll)

    runner._watch_config(config, miner, initial, 1)

    assert loads == [config]


@pytest.mark.parametrize(
    "first",
    [
        "    @(staticmethod if logging.INFO else None)\n"
        "    def handler():\n        pass\n",
        "    @(logging.INFO and (lambda c: c))\n    class Handler:\n        pass\n",
    ],
)
def test_load_config_repairs_a_decorator_on_a_class_first_statement(tmp_path, first):
    # The decorator runs in the class's own body.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\nclass Levels:\n{first}"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    _load_config(config)

    assert config.read_text(encoding="utf-8") == "import logging\n" + source


@pytest.mark.parametrize(
    "body, repaired",
    [
        ("    INFO = logging.INFO\n", True),
        ("    INFO = logging.INFO\n    logging = None\n", False),
    ],
)
def test_load_config_repairs_without_column_positions(tmp_path, body, repaired):
    # python -X no_debug_ranges keeps line numbers only.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\nclass Levels:\n{body}"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)
    script = (
        "import sys\nfrom pathlib import Path\n"
        "from TwitchChannelPointsMiner.runner import _load_config\n"
        "try:\n    _load_config(Path(sys.argv[1]))\n"
        "except RuntimeError as error:\n    print(error)\n"
    )

    result = subprocess.run(
        [sys.executable, "-X", "no_debug_ranges", "-c", script, str(config)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=Path(__file__).resolve().parents[1],
    )

    assert result.returncode == 0, result.stderr
    assert config.read_text(encoding="utf-8").startswith("import logging\n") is (
        repaired
    )
    assert ("is used but not defined" in result.stdout) is not repaired


def test_load_config_refuses_a_class_that_reads_its_own_binding_later(tmp_path):
    # The module-level use fails first; the class's use, which means the
    # class's own logging, would then quietly get the module's.
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "from types import SimpleNamespace\nLEVEL = logging.INFO\n"
        "class Levels:\n    LEVEL = logging.INFO\n"
        "    logging = SimpleNamespace(INFO=47)\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"logging is used but not defined"):
        _load_config(config)

    assert config.read_text(encoding="utf-8") == source


def test_the_watcher_isnt_misled_by_another_load_of_the_config(tmp_path, monkeypatch):
    # The dashboard's notification test loads config.py too, here while the
    # watcher applies an edit and after the user saved another one.
    first = f"CONFIG_VERSION = {CONFIG_VERSION}\n{_TAIL}"
    second = first.replace("STREAMERS = []", 'STREAMERS = ["one"]')
    third = first.replace("STREAMERS = []", 'STREAMERS = ["one", "two"]')
    config = _config(tmp_path, first)
    initial = _load_config(config)
    added = []

    def add_streamers(streamers):
        added.extend(streamers)
        if streamers == ["one"]:
            config.write_text(third, encoding="utf-8")
            _load_config(config)

    miner = SimpleNamespace(
        running=True,
        ws_pool=object(),
        add_streamers=add_streamers,
        remove_streamers=lambda _items: None,
        refresh_categories=lambda _config: None,
    )
    polls = []

    def poll(_interval):
        polls.append(None)
        if len(polls) == 1:
            config.write_text(second, encoding="utf-8")
        elif len(polls) == 4:
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", poll)

    runner._watch_config(config, miner, initial, 1)

    assert added == ["one", "two"]


@pytest.mark.parametrize(
    "body, binds_first",
    [
        # The class reads its own binding, made first: the module's use above
        # still needs the import.
        ("    logging = SimpleNamespace(INFO=47)\n    INFO = logging.INFO\n", True),
        # The assignment reads logging before it binds it.
        ("    logging = SimpleNamespace(INFO=logging.INFO)\n", False),
        # A loop, with or except target is bound before the body runs.
        (
            "    for logging in [SimpleNamespace(INFO=47)]:\n"
            "        INFO = logging.INFO\n",
            True,
        ),
        ("    for logging in [logging]:\n        pass\n", False),
        (
            "    with __import__('contextlib').nullcontext(\n"
            "        SimpleNamespace(INFO=47)\n    ) as logging:\n"
            "        INFO = logging.INFO\n",
            True,
        ),
        (
            "    try:\n        raise KeyError(47)\n"
            "    except KeyError as logging:\n        INFO = logging.args[0]\n",
            True,
        ),
        ("    INFO = (logging := SimpleNamespace(INFO=47)).INFO\n", True),
        # An annotation without a value binds nothing.
        (
            "    logging: object\n    INFO = logging.INFO\n"
            "    logging = SimpleNamespace(INFO=47)\n",
            False,
        ),
        # Deleting the class's binding sends later reads to the module.
        (
            "    logging = SimpleNamespace(INFO=47)\n    del logging\n"
            "    INFO = logging.INFO\n",
            False,
        ),
        (
            "    try:\n        raise KeyError(47)\n"
            "    except KeyError as logging:\n        pass\n"
            "    INFO = logging.INFO\n",
            False,
        ),
        (
            "    logging = SimpleNamespace(INFO=47)\n    for _ in range(2):\n"
            "        INFO = logging.INFO\n        logging = None\n        del logging\n",
            False,
        ),
    ],
    ids=[
        "binds-first",
        "reads-in-its-own-binding",
        "loop-target",
        "reads-in-the-loop-iterable",
        "with-target",
        "except-target",
        "walrus",
        "annotation-only",
        "reads-after-del",
        "reads-after-except",
        "deletes-in-a-loop",
    ],
)
def test_load_config_orders_a_class_body_reads_and_bindings(
    tmp_path, body, binds_first
):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "from types import SimpleNamespace\nLEVEL = logging.INFO\n"
        f"class Levels:\n{body}import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    if binds_first:
        assert _load_config(config).Levels.INFO == 47
        assert config.read_text(encoding="utf-8").startswith("import logging\n")
    else:
        with pytest.raises(RuntimeError, match=r"logging is used but not defined"):
            _load_config(config)
        assert config.read_text(encoding="utf-8") == source


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameters are 3.12+")
def test_load_config_doesnt_repair_a_bound_a_class_binds_itself(tmp_path):
    source = (
        f"CONFIG_VERSION = {CONFIG_VERSION}\n"
        "from types import SimpleNamespace\n"
        "class Levels:\n    def f[T: logging.INFO]():\n        pass\n"
        "    LEVEL = f.__type_params__[0].__bound__\n"
        "    logging = SimpleNamespace(INFO=47)\n"
        f"import logging\n{_TAIL}"
    )
    config = _config(tmp_path, source)

    with pytest.raises(RuntimeError, match=r"logging is used but not defined"):
        _load_config(config)


def test_load_config_migrates_and_reads_under_the_config_lock(tmp_path, monkeypatch):
    # Another loader's migration mustn't see a repair's write in progress.
    config = _config(tmp_path, f"CONFIG_VERSION = {CONFIG_VERSION}\n{_TAIL}")
    held = []
    migrate_config = runner.migrate_config

    def try_lock():
        acquired = runner.CONFIG_FILE_MUTEX.acquire(blocking=False)
        held.append(not acquired)
        if acquired:
            runner.CONFIG_FILE_MUTEX.release()

    def check_lock(path):
        other = threading.Thread(target=try_lock)
        other.start()
        other.join(timeout=10)
        return migrate_config(path)

    monkeypatch.setattr(runner, "migrate_config", check_lock)

    _load_config(config)

    assert held == [True]
