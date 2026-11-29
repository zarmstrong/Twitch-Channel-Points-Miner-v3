'use strict';

// The Config tab's History settings form (assets/history_settings.js).
// Run with: node tests/js/history-settings.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');
const {
  historySettingsChanges,
  historySettingsForm,
  normalizeHistorySettings,
} = require(path.join(__dirname, '..', '..', 'assets', 'history_settings.js'));

const loaded = (fields) => normalizeHistorySettings({
  retention_days: 730,
  import_analytics: true,
  retention_env_override: null,
  retention_env_ignored: false,
  retention_max_days: 36500,
  ...fields,
});

const formFor = (settings) => {
  const form = historySettingsForm(settings);
  return {
    retention: form.retentionValue,
    importChecked: form.importChecked,
    importIndeterminate: form.importIndeterminate,
  };
};

test('a save before the config has rendered writes nothing', () => {
  // The box starts unchecked and empty; the first /config read may fail.
  const untouched = { retention: '', importChecked: false, importIndeterminate: false };
  assert.equal(historySettingsChanges(null, untouched), null);
  assert.equal(historySettingsChanges(null, { ...untouched, retention: '30' }), null);
});

test('an untouched form saves nothing', () => {
  for (const settings of [
    loaded(),
    loaded({ import_analytics: false, retention_days: 0 }),
    loaded({ retention_days: null, import_analytics: null }),
    loaded({ retention_days: 100000 }),
  ]) {
    assert.deepEqual(historySettingsChanges(settings, formFor(settings)), {});
  }
});

test('only the changed fields are saved', () => {
  const settings = loaded();
  const form = formFor(settings);
  assert.deepEqual(historySettingsChanges(settings, { ...form, retention: ' 90 ' }), {
    retention_days: 90,
  });
  assert.deepEqual(historySettingsChanges(settings, { ...form, importChecked: false }), {
    import_analytics: false,
  });
});

test('an unreadable import setting is saved once clicked', () => {
  const settings = loaded({ import_analytics: null });
  const form = formFor(settings);
  assert.equal(form.importIndeterminate, true);
  // Clicking clears the indeterminate state; either value is then saved.
  for (const checked of [false, true]) {
    assert.deepEqual(
      historySettingsChanges(settings, { ...form, importChecked: checked, importIndeterminate: false }),
      { import_analytics: checked },
    );
  }
});

test('a missing or malformed answer counts as unknown, not as false', () => {
  for (const history of [undefined, null, {}, { import_analytics: 'yes', retention_days: '30' }]) {
    const settings = normalizeHistorySettings(history);
    assert.equal(settings.import_analytics, null);
    assert.equal(settings.retention_days, null);
    const form = historySettingsForm(settings);
    assert.equal(form.importIndeterminate, true);
    assert.equal(form.retentionPlaceholder, 'Set in config.py');
    assert.deepEqual(historySettingsChanges(settings, formFor(settings)), {});
  }
});

test('the box takes at most what the server saves', () => {
  assert.equal(historySettingsForm(loaded()).retentionMax, '36500');
  assert.equal(historySettingsForm(loaded({ retention_max_days: undefined })).retentionMax, '');
});

test('a configured retention above the cap is shown in a note, not in the box', () => {
  const settings = loaded({ retention_days: 100000 });
  const form = historySettingsForm(settings);
  // In the box, it would fail the box's own max and block every save.
  assert.equal(form.retentionValue, '');
  assert.equal(form.retentionPlaceholder, '100000 (set in config.py)');
  assert.match(form.note, /keeps raw rows for 100000 days, more than this box saves \(36500 at most\)/);
  assert.equal(historySettingsForm(loaded({ retention_days: 36500 })).retentionValue, '36500');
  assert.equal(historySettingsForm(loaded({ retention_days: 36500 })).note, '');
});

test('the environment variable note', () => {
  assert.match(
    historySettingsForm(loaded({ retention_env_override: 30 })).note,
    /TCPM_HISTORY_RETENTION_DAYS=30 is set, so History uses that value/,
  );
  assert.match(
    historySettingsForm(loaded({ retention_env_ignored: true })).note,
    /isn't a whole number of days, so History ignores it/,
  );
  const both = historySettingsForm(loaded({ retention_days: 100000, retention_env_override: 30 }));
  assert.match(both.note, /100000 days.*TCPM_HISTORY_RETENTION_DAYS=30/);
});
