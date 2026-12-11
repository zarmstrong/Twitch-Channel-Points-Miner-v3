"""Settings' runtime attributes as a fresh import leaves them (#282).

The slots are hidden from mypy behind `if not TYPE_CHECKING`, and the other
class attributes are only annotated: neither may change what the class holds
at runtime. Checked in a fresh interpreter, because conftest's autouse
fixture changes Settings in this process.
"""

import subprocess
import sys
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_fresh(code):
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_slots_are_unchanged_and_leave_member_descriptors():
    _run_fresh("""
        import types

        from TwitchChannelPointsMiner.classes.Settings import Settings

        slots = [
            "streamer_settings",
            "enable_analytics",
            "disable_ssl_cert_verification",
            "disable_at_in_nickname",
            "track_category_streamer_points",
        ]
        assert Settings.__slots__ == slots, Settings.__slots__
        for name in slots:
            descriptor = vars(Settings)[name]
            assert isinstance(descriptor, types.MemberDescriptorType), name
            # An unset slot is still found on the class: getattr returns the
            # descriptor, not the default.
            assert getattr(Settings, name, False) is descriptor, name
        assert getattr(Settings, "enable_analytics", False) is not False

        Settings.enable_analytics = True
        assert Settings.enable_analytics is True
        assert getattr(Settings, "enable_analytics", False) is True
        print("ok")
        """)


def test_annotated_attributes_are_unset_until_assigned():
    _run_fresh("""
        from TwitchChannelPointsMiner.classes.Settings import Settings

        names = [
            "latest_release_version",
            "update_instructions",
            "logger",
            "analytics_path",
            "config_path",
        ]
        for name in names:
            assert name not in vars(Settings), name
            assert not hasattr(Settings, name), name
            assert name not in Settings.__slots__, name
            try:
                getattr(Settings, name)
            except AttributeError:
                pass
            else:
                raise AssertionError(f"{name} was set")

        for name in names:
            value = object()
            setattr(Settings, name, value)
            assert getattr(Settings, name) is value, name
            assert hasattr(Settings, name), name

        Settings.latest_release_version = None
        assert Settings.latest_release_version is None
        assert hasattr(Settings, "latest_release_version")
        print("ok")
        """)
