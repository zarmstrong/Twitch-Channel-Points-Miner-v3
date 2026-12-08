"""SavedDropMarks keeps its drop ID index in step with the dict (#491)."""

import copy
import functools
from collections import UserString
import pickle
import random
from types import SimpleNamespace

import pytest

from tests import test_watch_reward_campaigns as reward_tests

# Its clock and inline claim threads, which its builders rely on.
from tests.test_watch_reward_campaigns import (  # noqa: F401 (fixtures)
    claims_run_inline,
    clock_at_test_start,
)
from TwitchChannelPointsMiner.classes.SavedDropMarks import SavedDropMarks, drop_id_of
from TwitchChannelPointsMiner.classes.Twitch import Twitch

MUTATORS = (
    "__init__",
    "__setitem__",
    "__delitem__",
    "pop",
    "popitem",
    "clear",
    "update",
    "setdefault",
    "__ior__",
)


def brute_force_index(marks):
    """The index rebuilt from the dict's items by a scan, as the code did
    before #491: {drop ID: [key, ...]} in dict order."""
    index = {}
    for key in dict(marks):
        index.setdefault(str(key).split("|", 1)[0], []).append(key)
    return index


def typed(keys):
    # 1, 1.0 and True are equal keys: tell them apart.
    return [(type(key), key) for key in keys]


def assert_index_consistent(marks):
    assert isinstance(marks, SavedDropMarks)
    index = marks._by_drop
    assert all(index.values()), "an index entry was left empty"
    assert {drop_id: typed(keys) for drop_id, keys in index.items()} == {
        drop_id: typed(keys) for drop_id, keys in brute_force_index(marks).items()
    }
    for drop_id, keys in brute_force_index(marks).items():
        assert typed(marks.keys_of(drop_id)) == typed(keys)
        assert list(marks.items_of(drop_id).items()) == [
            (key, dict.__getitem__(marks, key)) for key in keys
        ]


@pytest.fixture
def checked_marks(monkeypatch):
    """Check the index of a SavedDropMarks after every call of each of its
    mutating methods. Returns the names of the methods called."""
    calls = []

    def checked(name, method):
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            result = method(self, *args, **kwargs)
            calls.append(name)
            assert_index_consistent(self)
            return result

        return wrapper

    for name in MUTATORS:
        monkeypatch.setattr(
            SavedDropMarks, name, checked(name, getattr(SavedDropMarks, name))
        )
    return calls


def test_drop_id_of_is_the_key_before_its_first_separator():
    assert drop_id_of("d1") == "d1"
    assert drop_id_of("d1|art|x") == "d1"
    assert drop_id_of("d1|") == "d1"
    assert drop_id_of("|x") == ""
    assert drop_id_of(5) == "5"
    assert SavedDropMarks.drop_id_of("d10|y") == "d10"


@pytest.mark.parametrize(
    "build",
    [
        lambda: SavedDropMarks({"d1": 1, "d1|a": 2, "d10|b": 3}),
        lambda: SavedDropMarks([("d1", 1), ("d1|a", 2), ("d10|b", 3)]),
        lambda: SavedDropMarks(d1=1, **{"d1|a": 2, "d10|b": 3}),
        lambda: SavedDropMarks({"d1": 1}, **{"d1|a": 2, "d10|b": 3}),
    ],
)
def test_constructor_indexes_the_items(build):
    marks = build()
    assert marks == {"d1": 1, "d1|a": 2, "d10|b": 3}
    assert_index_consistent(marks)
    assert marks.keys_of("d1") == ["d1", "d1|a"]
    assert marks.items_of("d10") == {"d10|b": 3}
    assert SavedDropMarks() == {}
    assert SavedDropMarks()._by_drop == {}


def test_constructor_takes_at_most_one_positional_argument():
    with pytest.raises(TypeError):
        SavedDropMarks({}, {})


def test_overwrite_keeps_the_key_in_place_and_reinsert_moves_it_last():
    marks = SavedDropMarks()
    marks["d1|a"] = 1
    marks["d2"] = 2
    marks["d1|b"] = 3
    marks["d1|a"] = 4
    assert marks.keys_of("d1") == ["d1|a", "d1|b"]
    assert marks.items_of("d1") == {"d1|a": 4, "d1|b": 3}
    assert_index_consistent(marks)

    del marks["d1|a"]
    marks["d1|a"] = 5
    assert list(marks) == ["d2", "d1|b", "d1|a"]
    assert marks.keys_of("d1") == ["d1|b", "d1|a"]
    assert_index_consistent(marks)


def test_delitem_and_pop():
    marks = SavedDropMarks({"d1": 1, "d1|a": 2, "d10|b": 3})
    del marks["d1"]
    assert_index_consistent(marks)
    with pytest.raises(KeyError):
        del marks["d1"]
    assert marks.pop("d1|a") == 2
    assert_index_consistent(marks)
    assert "d1" not in marks._by_drop
    with pytest.raises(KeyError):
        marks.pop("d1|a")
    assert marks.pop("d1|a", None) is None
    assert marks.pop("missing", "default") == "default"
    assert marks == {"d10|b": 3}
    assert_index_consistent(marks)


def test_popitem_and_clear():
    marks = SavedDropMarks({"d1": 1, "d1|a": 2, "d10|b": 3})
    assert marks.popitem() == ("d10|b", 3)
    assert_index_consistent(marks)
    assert marks.popitem() == ("d1|a", 2)
    assert_index_consistent(marks)
    marks.clear()
    assert marks == {}
    assert marks._by_drop == {}
    with pytest.raises(KeyError):
        marks.popitem()


def test_update_with_a_mapping_pairs_and_keywords():
    marks = SavedDropMarks({"d1|a": 1})
    marks.update({"d1|a": 2, "d1|b": 3})
    marks.update([("d10|c", 4), ("d1", 5)])
    marks.update(d2=6)
    marks.update({"d3": 7}, d4=8)
    assert list(marks.items()) == [
        ("d1|a", 2),
        ("d1|b", 3),
        ("d10|c", 4),
        ("d1", 5),
        ("d2", 6),
        ("d3", 7),
        ("d4", 8),
    ]
    assert marks.keys_of("d1") == ["d1|a", "d1|b", "d1"]
    assert_index_consistent(marks)
    marks.update(marks)
    assert_index_consistent(marks)
    with pytest.raises(TypeError):
        marks.update({}, {})


def test_setdefault_and_in_place_or():
    marks = SavedDropMarks()
    assert marks.setdefault("d1|a", 1) == 1
    assert marks.setdefault("d1|a", 2) == 1
    assert marks.setdefault("d2") is None
    assert_index_consistent(marks)
    same = marks
    marks |= {"d1|b": 3}
    marks |= [("d10", 4)]
    assert marks is same
    assert isinstance(marks, SavedDropMarks)
    assert marks == {"d1|a": 1, "d2": None, "d1|b": 3, "d10": 4}
    assert_index_consistent(marks)


def test_copies_rebuild_the_index():
    marks = SavedDropMarks({"d1": 1, "d1|a": [2], "d10|b": 3})
    for copied in (
        copy.copy(marks),
        copy.deepcopy(marks),
        pickle.loads(pickle.dumps(marks)),
    ):
        assert type(copied) is SavedDropMarks
        assert copied == marks
        assert copied._by_drop is not marks._by_drop
        assert_index_consistent(copied)
        copied["d1|c"] = 4
        assert "d1|c" not in marks.keys_of("d1")
    assert copy.deepcopy(marks)["d1|a"] is not marks["d1|a"]
    # Copies that don't change the dict may be plain dicts.
    assert marks.copy() == marks
    assert (marks | {"d2": 5})["d2"] == 5
    assert "d2" not in marks
    assert_index_consistent(marks)


def test_lookup_of_a_drop_with_no_keys_adds_no_entry():
    marks = SavedDropMarks({"d10|b": 3})
    assert marks.keys_of("d1") == []
    assert marks.items_of("d1") == {}
    assert marks.keys_of(10) == []
    assert marks._by_drop == {"d10": {"d10|b": None}}


@pytest.mark.parametrize("drop_id", [[], {}, ["d10"], 10, None])
def test_lookup_of_an_id_that_is_no_string_finds_no_keys(drop_id):
    # As the scans these replace found none: a key's drop ID is a string.
    marks = SavedDropMarks({"d10|b": 3, "10": 4, "None|x": 5})
    assert marks.keys_of(drop_id) == []
    assert marks.items_of(drop_id) == {}
    twitch = object.__new__(Twitch)
    twitch.drop_progress_last_saved = marks
    twitch.drop_status_last_saved = {"10": "failed", "None|x": "failed"}
    assert twitch._Twitch__newest_saved_drop_minutes(drop_id) == -1
    assert twitch._Twitch__drop_saved_as_failed(drop_id) is False
    assert twitch._Twitch__saved_drop_snapshot_marks(drop_id) == ({}, {})


class UnhashableStr(str):
    # Defining __eq__ without __hash__ makes the subclass unhashable.
    __eq__ = str.__eq__


@pytest.mark.parametrize("make_id", [UnhashableStr, UserString])
def test_lookup_of_an_id_that_is_no_plain_string_compares_as_before(make_id):
    # Equal to a key's drop ID, as the scans these replace found it.
    drop_id = make_id("d10")
    marks = SavedDropMarks({"d10|b": 3, "d1|a": 9, "d10": 4})
    assert marks.keys_of(drop_id) == ["d10|b", "d10"]
    assert marks.items_of(drop_id) == {"d10|b": 3, "d10": 4}
    twitch = object.__new__(Twitch)
    twitch.drop_progress_last_saved = marks
    twitch.drop_status_last_saved = {"d10|b": "failed", "d1|a": "in_progress"}
    assert twitch._Twitch__newest_saved_drop_minutes(drop_id) == 4
    assert twitch._Twitch__drop_saved_as_failed(drop_id) is True
    assert twitch._Twitch__saved_drop_snapshot_marks(drop_id) == (
        {"d10|b": 3, "d10": 4},
        {"d10|b": "failed"},
    )
    twitch._Twitch__restore_saved_drop_snapshot_marks(drop_id, ({"d10": 1}, {}))
    assert dict(twitch.drop_progress_last_saved) == {"d1|a": 9, "d10": 1}
    assert dict(twitch.drop_status_last_saved) == {"d1|a": "in_progress"}
    assert_index_consistent(twitch.drop_progress_last_saved)
    assert_index_consistent(twitch.drop_status_last_saved)


@pytest.mark.parametrize(
    "args, kwargs, expected",
    [
        ((), {}, {"d1|a": 10, "d2": 20}),
        (({"d3|c": 30},), {}, {"d1|a": 10, "d2": 20, "d3|c": 30}),
        (({"d2": 21},), {"d1|b": 11}, {"d1|a": 10, "d2": 21, "d1|b": 11}),
    ],
)
def test_init_called_again_keeps_the_items_indexed(args, kwargs, expected):
    # dict.__init__ called on a dict that holds items keeps them.
    marks = SavedDropMarks({"d1|a": 10, "d2": 20})
    marks.__init__(*args, **kwargs)
    assert dict(marks) == expected
    assert_index_consistent(marks)


def test_equal_keys_of_other_types_keep_the_held_key_indexed():
    # 1, 1.0 and True are the same dict key, under other drop IDs.
    marks = SavedDropMarks()
    marks[1] = "a"
    marks[1.0] = "b"
    marks[True] = "c"
    assert list(marks.items()) == [(1, "c")]
    assert_index_consistent(marks)
    assert marks.pop(True) == "c"
    assert marks._by_drop == {}
    marks[True] = "d"
    del marks[1.0]
    assert marks._by_drop == {}
    marks[1.0] = "e"
    assert marks.setdefault(1) == "e"
    marks.update({True: "f"})
    assert_index_consistent(marks)
    assert marks.keys_of("1.0") == [1.0]


def test_random_operations_keep_the_index_consistent():
    rng = random.Random(491)
    keys = [
        "d1",
        "d1|art|x",
        "d1|",
        "d1|art|y",
        "d10|y",
        "d10",
        "|x",
        "",
        "5",
        5,
        5.0,
        1,
        True,
        "True|z",
        None,
    ]
    probes = ["d1", "d10", "", "5", "5.0", "1", "True", "None", "missing", 5]
    marks = SavedDropMarks()
    reference = {}

    def same_outcome(operation):
        outcomes = []
        for target in (marks, reference):
            try:
                outcomes.append(("value", operation(target)))
            except KeyError as error:
                outcomes.append(("KeyError", error.args))
        if outcomes[0][0] == "value" and outcomes[0][1] is marks:
            # |= returns the dict itself.
            assert outcomes[1][1] is reference
        else:
            assert outcomes[0] == outcomes[1]

    for _ in range(4000):
        key = rng.choice(keys)
        value = rng.randrange(100)
        clears = rng.random() < 0.05
        pairs = [
            (rng.choice(keys), rng.randrange(100)) for _ in range(rng.randrange(4))
        ]
        operation = rng.choice(
            [
                lambda d: d.__setitem__(key, value),
                lambda d: d.__setitem__(key, value),
                lambda d: d.__delitem__(key),
                lambda d: d.pop(key),
                lambda d: d.pop(key, "default"),
                lambda d: d.popitem(),
                lambda d: d.update(dict(pairs)),
                lambda d: d.update(pairs),
                lambda d: d.update(d1=value, **{"d10|kw": value}),
                lambda d: d.setdefault(key, value),
                lambda d: d.__ior__(pairs),
                lambda d: d.clear() if clears else None,
            ]
        )
        same_outcome(operation)
        assert [(type(k), k, v) for k, v in marks.items()] == [
            (type(k), k, v) for k, v in reference.items()
        ]
        assert_index_consistent(marks)
        for probe in probes:
            expected = {
                k: v for k, v in reference.items() if str(k).split("|", 1)[0] == probe
            }
            assert marks.items_of(probe) == expected
            assert typed(marks.keys_of(probe)) == typed(expected)
        assert all(marks._by_drop.values())


# What Twitch read before the index (#491), for comparison.


def scanned_newest_minutes(saved, drop_id):
    return max(
        (
            minutes
            for key, minutes in saved.items()
            if str(key).split("|", 1)[0] == drop_id
        ),
        default=-1,
    )


def scanned_saved_as_failed(saved, drop_id):
    return any(
        status == "failed"
        for key, status in saved.items()
        if str(key).split("|", 1)[0] == drop_id
    )


def test_twitch_wraps_whatever_dict_is_assigned():
    twitch = object.__new__(Twitch)
    assert twitch.drop_progress_last_saved is None
    assert twitch.drop_status_last_saved is None
    assert getattr(twitch, "drop_progress_last_saved", "unset") is None

    twitch.drop_progress_last_saved = {"d1|a": 1}
    twitch.drop_status_last_saved = {"d1|a": "failed"}
    for saved in (twitch.drop_progress_last_saved, twitch.drop_status_last_saved):
        assert type(saved) is SavedDropMarks
        assert_index_consistent(saved)
    assert twitch.drop_progress_last_saved == {"d1|a": 1}

    marks = SavedDropMarks({"d2": 2})
    twitch.drop_progress_last_saved = marks
    assert twitch.drop_progress_last_saved is marks
    twitch.drop_progress_last_saved = None
    assert twitch.drop_progress_last_saved is None


def test_twitch_keeps_the_marks_behind_properties():
    # A slot of either public name would bypass the wrapping setter.
    assert "drop_progress_last_saved" not in Twitch.__slots__
    assert "drop_status_last_saved" not in Twitch.__slots__
    assert "_drop_progress_marks" in Twitch.__slots__
    assert "_drop_status_marks" in Twitch.__slots__
    for name in ("drop_progress_last_saved", "drop_status_last_saved"):
        attribute = Twitch.__dict__[name]
        assert isinstance(attribute, property)
        assert attribute.fset is not None


def test_twitch_index_stays_consistent_across_save_rollback_and_removal(
    checked_marks,
):
    twitch = reward_tests.snapshot_twitch()
    progress = twitch.drop_progress_last_saved
    status = twitch.drop_status_last_saved
    written = []

    def save(key, minutes, drop_status="in_progress"):
        return twitch._Twitch__save_drop_snapshot_if_new(
            key, minutes, drop_status, lambda: written.append(key)
        )

    def save_watched(drop_id, minutes):
        drop = SimpleNamespace(id=drop_id, current_minutes_watched=minutes)
        return twitch._Twitch__save_watched_drop_progress_if_new(
            drop, lambda: written.append(drop_id)
        )

    # Saved.
    assert save("d1|art|a", 10) is True
    assert save("d1|art|b", 20) is True
    assert save("d10|art|c", 30, "failed") is True
    assert save_watched("d1", 15) == -1
    twitch._Twitch__mark_drop_snapshot_saved("d1|art|", 5, "in_progress")
    assert save("d1|art|a", 25) is True
    assert progress.keys_of("d1") == ["d1|art|a", "d1|art|b", "d1", "d1|art|"]
    assert progress.keys_of("d10") == ["d10|art|c"]
    assert status.keys_of("d1") == ["d1|art|a", "d1|art|b", "d1|art|"]

    # Answers as the scan gave.
    for drop_id in ("d1", "d10", "d", "missing", ""):
        assert twitch._Twitch__newest_saved_drop_minutes(
            drop_id
        ) == scanned_newest_minutes(progress, drop_id)
        assert twitch._Twitch__drop_saved_as_failed(drop_id) == scanned_saved_as_failed(
            status, drop_id
        )
    assert twitch._Twitch__newest_saved_drop_minutes("d1") == 25
    assert twitch._Twitch__newest_saved_drop_minutes("d") == -1
    assert twitch._Twitch__drop_saved_as_failed("d1") is False
    assert twitch._Twitch__drop_saved_as_failed("d10") is True

    # Rolled back: a key added after the read goes, one changed after it
    # is put back, in its place; the other drop is left alone.
    before = (list(progress.items()), list(status.items()))
    marks = twitch._Twitch__saved_drop_snapshot_marks("d1")
    assert marks == (progress.items_of("d1"), status.items_of("d1"))
    assert save("d1|art|new", 40, "failed") is True
    assert save("d1|art|b", 45, "failed") is True
    assert save("d10|art|c", 50, "failed") is True
    assert twitch._Twitch__drop_saved_as_failed("d1") is True
    twitch._Twitch__restore_saved_drop_snapshot_marks("d1", marks)
    assert list(progress.items()) == [
        (key, 50 if key == "d10|art|c" else minutes) for key, minutes in before[0]
    ]
    assert list(status.items()) == before[1]
    assert twitch._Twitch__drop_saved_as_failed("d1") is False

    # Removed: the window started over.
    twitch._Twitch__forget_saved_drop_snapshots({"d1"})
    assert progress == {"d10|art|c": 50}
    assert status == {"d10|art|c": "failed"}
    assert progress.keys_of("d1") == []
    assert twitch._Twitch__newest_saved_drop_minutes("d1") == -1
    twitch._Twitch__forget_saved_drop_snapshots({"d10", "missing"})
    assert progress == {}
    assert status == {}
    assert progress._by_drop == {}
    assert status._by_drop == {}
    assert set(checked_marks) >= {"__init__", "__setitem__", "__delitem__", "pop"}


def test_forget_on_a_twitch_built_without_init_does_nothing():
    twitch = object.__new__(Twitch)
    twitch._Twitch__forget_saved_drop_snapshots({"d1"})
    assert twitch.drop_progress_last_saved is None


@pytest.mark.parametrize("retry", ["sync", "listing"])
def test_failing_variant_write_rolls_back_consistently(
    checked_marks, monkeypatch, tmp_path, retry
):
    # A drop saved as variants whose second write fails has only that
    # variant's marks put back (see the test it runs).
    restored = []
    restore = Twitch._Twitch__restore_saved_drop_snapshot_marks

    def counted_restore(self, drop_id, marks):
        restored.append(drop_id)
        return restore(self, drop_id, marks)

    monkeypatch.setattr(
        Twitch, "_Twitch__restore_saved_drop_snapshot_marks", counted_restore
    )
    reward_tests.test_closure_of_a_drop_saved_as_variants_rolls_back_only_the_one_not_written(
        monkeypatch, tmp_path, retry
    )
    assert restored == ["group-watch#0"]
    assert "__delitem__" in checked_marks or "update" in checked_marks
