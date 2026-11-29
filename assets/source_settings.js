// The Config tab's Stream sources switches (assets/script.js), kept in its
// own file so tests/js/source-settings.test.js can drive it without a
// browser.
//
// GET /config's "sources" are the sources as the miner runs them.
// "always_on_sources" can't be turned off, "locked_sources" can't be turned
// on until config.py changes, "sources_editable" is false when a save
// would write over settings the switches can't show, and
// "followers_without_watch_streaks" is true when the list leaves an
// enabled Followers source out.

var LOCKED_SOURCE_TITLES = {
    badges: "Badge campaigns need MINE_CONFIG['drop_badge_catalog'] = True in config.py.",
    wildcard_categories: 'Wildcard categories need Drops-only channels (category_drops_enabled) turned on.'
};

// How one source's switch shows: { checked, disabled, title }.
function sourceSwitchState(source, config) {
    config = config && typeof config === 'object' ? config : {};
    var sources = config.sources && typeof config.sources === 'object' ? config.sources : {};
    var alwaysOn = Array.isArray(config.always_on_sources) ? config.always_on_sources : [];
    var locked = Array.isArray(config.locked_sources) ? config.locked_sources : [];
    var editable = config.sources_editable !== false;
    if (alwaysOn.indexOf(source) !== -1) {
        // The miner always runs it; the row only sets its order.
        return {
            checked: true,
            disabled: true,
            title: 'Always on: the miner mines these while config.py lists any. Drag the row to change its order.'
        };
    }
    if (locked.indexOf(source) !== -1) {
        return {
            checked: false,
            disabled: true,
            title: LOCKED_SOURCE_TITLES[source] || ''
        };
    }
    var title = '';
    if (source === 'followers' && config.followers_without_watch_streaks === true) {
        // A save keeps FOLLOWERS out of the list while this stays on.
        title = 'streamer_source_priority leaves StreamerSource.FOLLOWERS out, so followed '
            + 'channels not in STREAMERS get no watch streaks and come after the listed '
            + 'sources. Saving keeps that; add it to the list in config.py to change it.';
    }
    return { checked: sources[source] === true, disabled: !editable, title: title };
}

// The values a save sends, from [{ source, checked, disabled }]. A disabled
// switch keeps its setting: the always-on sources are kept by the order, and
// a locked or read-only one isn't changed.
function sourceSaveValues(switches) {
    var values = {};
    (switches || []).forEach(function (item) {
        if (!item.disabled) values[item.source] = item.checked === true;
    });
    return values;
}

if (typeof module === 'object' && module.exports) {
    module.exports = {
        sourceSaveValues: sourceSaveValues,
        sourceSwitchState: sourceSwitchState
    };
}
