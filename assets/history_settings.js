// The Config tab's History settings form (assets/script.js), kept in its own
// file so tests/js/history-settings.test.js can drive it without a browser.
//
// GET /config's "history" object is the settings as the miner reads them; a
// value the dashboard can't read is null, and the form leaves it alone
// unless the user changes it.

// The settings to compare the form with: anything missing or of the wrong
// type counts as unknown (null), so an incomplete answer never makes an
// untouched field look changed.
function normalizeHistorySettings(history) {
    history = history && typeof history === 'object' ? history : {};
    var retention = history.retention_days;
    var max = history.retention_max_days;
    var override = history.retention_env_override;
    return {
        retention_days: Number.isInteger(retention) && retention >= 0 ? retention : null,
        import_analytics: typeof history.import_analytics === 'boolean'
            ? history.import_analytics
            : null,
        retention_max_days: Number.isInteger(max) && max >= 0 ? max : null,
        retention_env_override: Number.isInteger(override) && override >= 0 ? override : null,
        retention_env_ignored: history.retention_env_ignored === true
    };
}

// What the form shows for normalized settings: the retention box's value,
// placeholder and max, the checkbox, and the note under the form.
function historySettingsForm(settings) {
    var retention = settings.retention_days;
    var max = settings.retention_max_days;
    var tooLarge = retention !== null && max !== null && retention > max;
    var notes = [];
    if (tooLarge) {
        // The box couldn't submit it, so it stays empty and untouched.
        notes.push('config.py keeps raw rows for ' + retention + ' days, more than this box ' +
            'saves (' + max + ' at most). History uses that value until you enter another.');
    }
    if (settings.retention_env_override !== null) {
        notes.push('TCPM_HISTORY_RETENTION_DAYS=' + settings.retention_env_override +
            ' is set, so History uses that value instead of this one.');
    } else if (settings.retention_env_ignored) {
        notes.push('TCPM_HISTORY_RETENTION_DAYS is set but isn\'t a whole number of days, ' +
            'so History ignores it and uses this value.');
    }
    return {
        retentionValue: retention === null || tooLarge ? '' : String(retention),
        retentionPlaceholder: retention === null
            ? 'Set in config.py'
            : (tooLarge ? retention + ' (set in config.py)' : ''),
        retentionMax: max === null ? '' : String(max),
        importChecked: settings.import_analytics === true,
        // An unreadable value shows as neither; clicking it sets one.
        importIndeterminate: settings.import_analytics === null,
        note: notes.join(' ')
    };
}

// The fields to save: those the user changed from the loaded settings.
// loaded is normalizeHistorySettings()'s result, or null before a config
// has rendered, when nothing can be compared and null is returned.  form is
// { retention: the box's text, importChecked, importIndeterminate }.
function historySettingsChanges(loaded, form) {
    if (!loaded) return null;
    var values = {};
    var retention = String(form.retention || '').trim();
    if (retention !== '' && Number(retention) !== loaded.retention_days) {
        values.retention_days = Number(retention);
    }
    if (!form.importIndeterminate && form.importChecked !== loaded.import_analytics) {
        values.import_analytics = form.importChecked === true;
    }
    return values;
}

if (typeof module === 'object' && module.exports) {
    module.exports = {
        historySettingsChanges: historySettingsChanges,
        historySettingsForm: historySettingsForm,
        normalizeHistorySettings: normalizeHistorySettings
    };
}
