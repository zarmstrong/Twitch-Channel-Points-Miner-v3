// The Config tab's Stream sources switches (assets/script.js), kept in its
// own file so tests/js/source-settings.test.js can drive it without a
// browser.
//
// GET /config's "sources" are the sources as the miner runs them, each from
// its own MINE_CONFIG setting. "locked_sources" can't be turned on until
// config.py changes, "sources_editable" is false when a save would write
// over settings the switches can't show, and
// "followers_without_watch_streaks" is true when followed channels run
// without watch streaks.

var LOCKED_SOURCE_TITLES = {
    badges: "Badge campaigns need MINE_CONFIG['drop_badge_catalog'] = True in config.py.",
    wildcard_categories: 'Wildcard categories need Drops-only channels (category_drops_enabled) turned on.'
};

// How one source's switch shows: { checked, disabled, title }.
function sourceSwitchState(source, config) {
    config = config && typeof config === 'object' ? config : {};
    var sources = config.sources && typeof config.sources === 'object' ? config.sources : {};
    var locked = Array.isArray(config.locked_sources) ? config.locked_sources : [];
    var editable = config.sources_editable !== false;
    if (locked.indexOf(source) !== -1) {
        return {
            checked: false,
            disabled: true,
            title: LOCKED_SOURCE_TITLES[source] || ''
        };
    }
    var title = '';
    if (source === 'followers' && config.followers_without_watch_streaks === true) {
        title = 'Followed channels not in STREAMERS get no watch streaks. Set '
            + "MINE_CONFIG['followers_watch_streak'] to True in config.py to change it.";
    }
    return { checked: sources[source] === true, disabled: !editable, title: title };
}

// The values a save sends, from [{ source, checked, disabled }]. A disabled
// switch keeps its setting: a locked or read-only one isn't changed. The
// server writes only the settings that differ from config.py.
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
