"""Names of the per-streamer chart files in the analytics folder."""

CHART_SUFFIX = ".json"

# The miner's own files in the analytics folder whose name a Twitch username
# can also take (letters, digits and underscores). They are written under
# other locks than the charts, so a channel with one of these names keeps its
# chart in a file of its own (#621). Files with a "." in their stem, such as
# history.sqlite3, can't collide and don't belong here.
REPORT_FILES = frozenset(
    {"dashboard_prefs.json", "drops_by_category.json", "now_watching.json"}
)

# Twitch usernames never contain a ".", so no other channel's chart has this
# name either.
_COLLIDING_SUFFIX = ".channel" + CHART_SUFFIX


def chart_file_name(username: str) -> str:
    """The analytics file that holds ``username``'s chart."""

    name = username + CHART_SUFFIX
    return username + _COLLIDING_SUFFIX if name in REPORT_FILES else name


def chart_username(file_name: str) -> str | None:
    """The username whose chart ``file_name`` holds, or None when it is not a
    chart. The inverse of ``chart_file_name``."""

    if not file_name.endswith(CHART_SUFFIX) or file_name in REPORT_FILES:
        return None
    if file_name.endswith(_COLLIDING_SUFFIX):
        username = file_name.removesuffix(_COLLIDING_SUFFIX)
        if username + CHART_SUFFIX in REPORT_FILES:
            return username
    return file_name.removesuffix(CHART_SUFFIX)
