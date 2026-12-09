"""What was last saved to the Drops report, indexed by drop ID.

`Twitch.drop_progress_last_saved` and `Twitch.drop_status_last_saved` are
keyed by the drop ID alone (the minute watcher's keys) or by the drop ID, a
"|" and the rest of a tracking key (see `Twitch.__drop_tracking_key`). Both
grow for the whole session, and the quest sync reads them drop by drop under
the watch-reward lock, so a scan of the whole dict per drop would hold that
lock for longer and longer (#491).
"""

_MISSING = object()


def drop_id_of(key) -> str:
    """The drop ID a saved key belongs to: the key before its first "|"."""
    return str(key).split("|", 1)[0]


class SavedDropMarks(dict):
    """A dict that also indexes its keys by drop ID (see drop_id_of), so
    that the keys of one drop are found without a scan of the others.

    Every mutating dict method is overridden to keep the index in step; the
    C implementations of dict.__init__ and dict.update would bypass
    __setitem__. The index holds each drop's keys in the order the dict
    holds them."""

    __slots__ = ("_by_drop",)

    def __init__(self, *args, **kwargs):
        dict.__init__(self)
        # {drop ID: {key: None}}: a dict as an ordered set of the keys.
        # Rebuilt from what the dict holds: a second __init__ call keeps
        # the items, as dict's does.
        self._by_drop = {}
        for key in dict.keys(self):
            self._index_add(key)
        self.update(*args, **kwargs)

    def __reduce__(self):
        # copy, deepcopy and pickle rebuild the index from the items.
        return (type(self), (dict(self),))

    drop_id_of = staticmethod(drop_id_of)

    def _keys_of(self, drop_id):
        # The index answers for a plain string, which the miner's drop IDs
        # are. Any other ID (a str subclass, which may compare or hash
        # differently, a UserString, an unhashable one) is compared with
        # each key's drop ID, as before the index.
        if type(drop_id) is str:
            return self._by_drop.get(drop_id, ())
        return [key for key in dict.keys(self) if drop_id_of(key) == drop_id]

    def keys_of(self, drop_id) -> list:
        """The drop's keys, in dict order."""
        return list(self._keys_of(drop_id))

    def items_of(self, drop_id) -> dict:
        """The drop's keys and values, in dict order."""
        return {key: dict.__getitem__(self, key) for key in self._keys_of(drop_id)}

    def _index_add(self, key):
        self._by_drop.setdefault(drop_id_of(key), {})[key] = None

    def _index_remove(self, key):
        """Remove a key the dict no longer holds from the index. The key
        given can differ from the one the dict held while equal to it (1.0
        for 1): when its own drop ID's keys don't hold it, it is looked for
        among the others."""
        drop_id: str | None = drop_id_of(key)
        keys = self._by_drop.get(drop_id)
        if keys is None or key not in keys:
            drop_id = next(
                (found for found, keys in self._by_drop.items() if key in keys),
                None,
            )
            if drop_id is None:
                return
            keys = self._by_drop[drop_id]
        del keys[key]
        if not keys:
            del self._by_drop[drop_id]

    def __setitem__(self, key, value):
        # An existing key keeps its place (and the key object the dict
        # holds), as in the dict.
        new = key not in self
        dict.__setitem__(self, key, value)
        if new:
            self._index_add(key)

    def __delitem__(self, key):
        dict.__delitem__(self, key)
        self._index_remove(key)

    def pop(self, key, default=_MISSING):
        if key not in self:
            if default is _MISSING:
                raise KeyError(key)
            return default
        value = dict.pop(self, key)
        self._index_remove(key)
        return value

    def popitem(self):
        key, value = dict.popitem(self)
        self._index_remove(key)
        return key, value

    def clear(self):
        dict.clear(self)
        self._by_drop.clear()

    def update(self, *args, **kwargs):
        if len(args) > 1:
            raise TypeError(f"update expected at most 1 argument, got {len(args)}")
        if args:
            other = args[0]
            if hasattr(other, "keys"):
                for key in list(other.keys()):
                    self[key] = other[key]
            else:
                for key, value in other:
                    self[key] = value
        for key, value in kwargs.items():
            self[key] = value

    def setdefault(self, key, default=None):
        if key in self:
            return dict.__getitem__(self, key)
        self[key] = default
        return default

    # mypy matches an in-place operator against the overloads of dict.__or__
    # and refuses any single signature for it, even an untyped one.
    def __ior__(self, other):  # type: ignore[misc]
        self.update(other)
        return self
