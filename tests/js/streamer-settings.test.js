'use strict';

// The Configure dialog's form logic in assets/streamer_settings.js.
// Run with: node tests/js/streamer-settings.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');

const {
  BET_DELAY_MODES,
  BET_FILTER_CONDITIONS,
  BET_FILTER_KEYS,
  BET_STRATEGIES,
  STREAMER_CHAT_PRESENCES,
  STREAMER_SETTING_FORM,
  streamerFilterLocked,
  streamerInheritedPointsLimit,
  streamerSettingsChanges,
  streamerSettingsFieldsOf,
  streamerSettingsFormValues,
  STREAMER_SETTING_INHERIT,
  streamerInheritedText,
} = require(path.join(__dirname, '..', '..', 'assets', 'streamer_settings.js'));

function settings(changes = {}, betChanges = {}) {
  return {
    favorite: false,
    make_predictions: true,
    follow_raid: true,
    claim_drops: true,
    claim_moments: true,
    watch_streak: true,
    community_goals: false,
    chat: 'ONLINE',
    gift_sub_thanks: false,
    gift_sub_message: 'Thanks for the sub!',
    points_limit: 500,
    streak_only: false,
    bet: {
      strategy: 'SMART',
      percentage: 5,
      percentage_gap: 20,
      max_points: 50000,
      minimum_points: 0,
      stealth_mode: false,
      delay_mode: 'FROM_END',
      delay: 6,
      filter_condition: null,
      ...betChanges,
    },
    ...changes,
  };
}

// The changes a save sends after edit(values) changes the opened form.
// context: the streamer's unknown and inherited settings and the global
// defaults.
function changesAfter(opened, edit, context = {}) {
  const initial = streamerSettingsFormValues(opened, context.unknown, context.inherited);
  const values = { ...initial };
  edit(values);
  return streamerSettingsChanges(initial, values, context);
}

const optionNames = (options) => options.map((option) => option[0]);

test('the choices match the miner\'s enums and the config editor\'s lists', () => {
  // TwitchChannelPointsMiner/classes/entities/Bet.py and Chat.py.
  assert.deepEqual(optionNames(BET_STRATEGIES).sort(), [
    'HIGH_ODDS', 'MOST_VOTED', 'NUMBER_1', 'NUMBER_2', 'NUMBER_3', 'NUMBER_4', 'NUMBER_5',
    'NUMBER_6', 'NUMBER_7', 'NUMBER_8', 'PERCENTAGE', 'SMART', 'SMART_MONEY',
  ]);
  assert.deepEqual(optionNames(BET_DELAY_MODES).sort(), ['FROM_END', 'FROM_START', 'PERCENTAGE']);
  assert.deepEqual(optionNames(BET_FILTER_CONDITIONS).sort(), ['GT', 'GTE', 'LT', 'LTE']);
  assert.deepEqual(optionNames(BET_FILTER_KEYS).sort(), [
    'DECISION_POINTS', 'DECISION_USERS', 'ODDS', 'ODDS_PERCENTAGE', 'PERCENTAGE_USERS',
    'TOP_POINTS', 'TOTAL_POINTS', 'TOTAL_USERS',
  ]);
  assert.deepEqual(optionNames(STREAMER_CHAT_PRESENCES).sort(), ['ALWAYS', 'NEVER', 'OFFLINE', 'ONLINE']);
  // Bet.calculate() compares OutcomeKeys.TOP_POINTS for SMART_MONEY.
  assert.match(BET_STRATEGIES.find((option) => option[0] === 'SMART_MONEY')[1], /largest single prediction/);
});

test('the form covers every streamer and bet setting', () => {
  const names = STREAMER_SETTING_FORM.filter((item) => item.name).map((item) => item.name).sort();
  const bet = STREAMER_SETTING_FORM.filter((item) => item.bet).map((item) => item.bet).sort();
  assert.deepEqual(names, [
    'chat', 'claim_drops', 'claim_moments', 'community_goals', 'favorite', 'follow_raid',
    'gift_sub_message', 'gift_sub_thanks', 'make_predictions', 'points_limit', 'streak_only', 'watch_streak',
  ]);
  assert.deepEqual(bet, [
    'delay', 'delay_mode', 'filter_condition', 'max_points', 'minimum_points', 'percentage',
    'percentage_gap', 'stealth_mode', 'strategy',
  ]);
  // Every form value the form reads is one streamerSettingsFormValues gives.
  const values = streamerSettingsFormValues(settings());
  STREAMER_SETTING_FORM.forEach((item) => item.fields.forEach((field) => {
    assert.ok(Object.prototype.hasOwnProperty.call(values, field), field);
  }));
});

test('an untouched form sends nothing', () => {
  const opened = settings({ points_limit: 300, streak_only: 12 }, {
    delay: 0.25,
    delay_mode: 'PERCENTAGE',
    filter_condition: { by: 'ODDS', where: 'GTE', value: 1.3 },
  });
  assert.deepEqual(changesAfter(opened, () => {}), { settings: {} });
});

test('each changed setting is sent with its type, and only those', () => {
  const result = changesAfter(settings(), (values) => {
    values.favorite = true;
    values.points_limit = ' 2500 ';
    values.chat = 'ALWAYS';
    values.gift_sub_message = 'Thanks, {gifter}!';
    values.bet_strategy = 'NUMBER_2';
    values.bet_max_points = '1000';
    values.bet_stealth_mode = 'true';
    values.bet_delay = '2.5';
  });
  assert.deepEqual(result, {
    settings: {
      favorite: true,
      points_limit: 2500,
      chat: 'ALWAYS',
      gift_sub_message: 'Thanks, {gifter}!',
      bet: { strategy: 'NUMBER_2', max_points: 1000, stealth_mode: true, delay: 2.5 },
    },
  });
});

test('no limit is its own choice, refused while the global settings set a limit', () => {
  const noLimit = (values) => {
    values.no_points_limit = true;
  };
  assert.equal(streamerSettingsFormValues(settings({ points_limit: null })).no_points_limit, true);
  assert.equal(streamerSettingsFormValues(settings({ points_limit: 400 })).no_points_limit, false);
  assert.deepEqual(changesAfter(settings({ points_limit: 400 }), noLimit), { settings: { points_limit: null } });
  assert.deepEqual(changesAfter(settings({ points_limit: 400 }), noLimit, {
    defaults: { points_limit: null },
  }), { settings: { points_limit: null } });
  // An emptied box is a mistake, not no limit.
  assert.equal(changesAfter(settings({ points_limit: 400 }), (values) => {
    values.points_limit = '';
  }).error.field, 'points_limit');
  // A limit typed after No limit is unticked.
  assert.deepEqual(changesAfter(settings({ points_limit: null }), (values) => {
    values.no_points_limit = false;
    values.points_limit = '50';
  }), { settings: { points_limit: 50 } });
  // An unknown limit can be removed, and is left alone untouched.
  assert.deepEqual(changesAfter(settings(), noLimit, { unknown: ['points_limit'] }), { settings: { points_limit: null } });
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.favorite = true;
  }, { unknown: ['points_limit'] }), { settings: { favorite: true } });
  // A streamer's limit of None takes the global one.
  const withGlobal = changesAfter(settings({ points_limit: 400 }), noLimit, { defaults: { points_limit: 1000 } });
  assert.equal(withGlobal.error.field, 'no_points_limit');
  assert.match(withGlobal.error.message, /limit of 1000/);
  const unreadable = changesAfter(settings({ points_limit: 400 }), noLimit, {
    defaults: { points_limit: null },
    defaultsUnknown: ['points_limit'],
  });
  assert.match(unreadable.error.message, /may set a points limit/);
  assert.equal(streamerInheritedPointsLimit({ points_limit: 5 }, []), 5);
  assert.equal(streamerInheritedPointsLimit({ points_limit: null }, []), null);
  assert.equal(streamerInheritedPointsLimit({}, ['points_limit']), undefined);
});

test('streak only is false, true, or the minutes typed', () => {
  assert.deepEqual(streamerSettingsFormValues(settings({ streak_only: 12 })).streak_only_minutes, '12');
  assert.equal(streamerSettingsFormValues(settings({ streak_only: true })).streak_only, true);
  assert.equal(streamerSettingsFormValues(settings({ streak_only: true })).streak_only_minutes, '');
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.streak_only = true;
  }), { settings: { streak_only: true } });
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.streak_only = true;
    values.streak_only_minutes = '5';
  }), { settings: { streak_only: 5 } });
  assert.deepEqual(changesAfter(settings({ streak_only: 12 }), (values) => {
    values.streak_only_minutes = '';
  }), { settings: { streak_only: true } });
  // Minutes typed with the box unticked change nothing.
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.streak_only_minutes = '9';
  }), { settings: {} });
  assert.equal(changesAfter(settings(), (values) => {
    values.streak_only = true;
    values.streak_only_minutes = '0';
  }).error.field, 'streak_only_minutes');
});

test('a new bet filter is sent whole, a changed one by its changed parts, and null once off', () => {
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.filter_enabled = true;
    values.filter_by = 'TOP_POINTS';
    values.filter_where = 'LT';
    values.filter_value = '2000';
  }), { settings: { bet: { filter_condition: { by: 'TOP_POINTS', where: 'LT', value: 2000 } } } });
  const filtered = settings({}, { filter_condition: { by: 'ODDS', where: 'GTE', value: 1.3 } });
  assert.deepEqual(changesAfter(filtered, (values) => {
    values.filter_enabled = false;
  }), { settings: { bet: { filter_condition: null } } });
  assert.deepEqual(changesAfter(filtered, (values) => {
    values.filter_where = 'GT';
  }), { settings: { bet: { filter_condition: { where: 'GT' } } } });
  // Fields of a filter that is off change nothing.
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.filter_by = 'ODDS';
  }), { settings: {} });
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.filter_enabled = true;
    values.filter_value = '';
  }).error, { field: 'filter_value', message: 'The filter value must be a number.' });
});

test('a filter in the global settings locks the filter on', () => {
  assert.equal(streamerFilterLocked({ bet: { filter_condition: null } }), false);
  assert.equal(streamerFilterLocked({}), false);
  assert.equal(streamerFilterLocked(null), false);
  assert.equal(streamerFilterLocked({ bet: { filter_condition: { by: 'ODDS', where: 'GT', value: 1 } } }), true);
  // One config.py sets in a way the dashboard can't read may be on.
  assert.equal(streamerFilterLocked({ bet: { filter_condition: null } }, ['bet.filter_condition']), true);
  assert.equal(streamerFilterLocked({ bet: { filter_condition: null } }, ['bet.delay']), false);
});

test('a filter can\'t be turned off while the global settings set one or may', () => {
  const filtered = settings({}, { filter_condition: { by: 'ODDS', where: 'GT', value: 1 } });
  const off = (values) => {
    values.filter_enabled = false;
  };
  assert.equal(changesAfter(filtered, off, {
    defaults: { bet: { filter_condition: { by: 'ODDS', where: 'GT', value: 1 } } },
  }).error.field, 'filter_enabled');
  assert.equal(changesAfter(filtered, off, {
    defaults: { bet: { filter_condition: null } },
    defaultsUnknown: ['bet.filter_condition'],
  }).error.field, 'filter_enabled');
  assert.deepEqual(changesAfter(filtered, off, {
    defaults: { bet: { filter_condition: null } },
  }), { settings: { bet: { filter_condition: null } } });
});

test('a setting the dashboard can\'t read opens unknown', () => {
  assert.deepEqual(
    streamerSettingsFieldsOf(['favorite', 'bet.delay', 'bet.filter_condition', 'streak_only']).sort(),
    ['bet_delay', 'favorite', 'filter_by', 'filter_enabled', 'filter_value', 'filter_where', 'streak_only', 'streak_only_minutes'],
  );
  const values = streamerSettingsFormValues(settings({ points_limit: 5 }, { filter_condition: { by: 'ODDS', where: 'GT', value: 1 } }), [
    'favorite', 'points_limit', 'chat', 'bet.delay', 'bet.filter_condition',
  ]);
  assert.equal(values.favorite, null);
  assert.equal(values.points_limit, '');
  assert.equal(values.no_points_limit, null);
  assert.equal(values.chat, '');
  assert.equal(values.bet_delay, '');
  // The delay mode is read on its own.
  assert.equal(values.bet_delay_mode, 'FROM_END');
  assert.equal(values.filter_enabled, null);
  assert.equal(values.filter_by, '');
  assert.equal(values.filter_value, '');
  assert.equal(values.watch_streak, true);
});

test('an unknown setting is sent once filled in, even with the value shown for it', () => {
  const context = { unknown: ['favorite', 'bet.percentage', 'chat'] };
  // Untouched: nothing is sent for it.
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.watch_streak = false;
  }, context), { settings: { watch_streak: false } });
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.favorite = false;
    values.bet_percentage = '5';
    values.chat = 'ONLINE';
  }, context), { settings: { favorite: false, chat: 'ONLINE', bet: { percentage: 5 } } });
  // Emptied again, it is left alone.
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.bet_percentage = '';
  }, context), { settings: {} });
});

test('a delay or delay mode config.py sets unreadably needs the other one chosen with it', () => {
  const modeUnknown = { unknown: ['bet.delay_mode'] };
  assert.equal(changesAfter(settings(), (values) => {
    values.bet_delay = '3';
  }, modeUnknown).error.field, 'bet_delay_mode');
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.bet_delay = '3';
    values.bet_delay_mode = 'FROM_START';
  }, modeUnknown), { settings: { bet: { delay_mode: 'FROM_START', delay: 3 } } });

  const delayUnknown = { unknown: ['bet.delay'] };
  // Another mode leaves the unknown delay alone.
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.bet_delay_mode = 'FROM_START';
  }, delayUnknown), { settings: { bet: { delay_mode: 'FROM_START' } } });
  assert.equal(changesAfter(settings(), (values) => {
    values.bet_delay_mode = 'PERCENTAGE';
  }, delayUnknown).error.field, 'bet_delay');
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.bet_delay_mode = 'PERCENTAGE';
    values.bet_delay = '0.5';
  }, delayUnknown), { settings: { bet: { delay_mode: 'PERCENTAGE', delay: 0.5 } } });
});

test('a whole number JavaScript can\'t hold exactly is refused', () => {
  const errorFor = (field, value) => changesAfter(settings(), (values) => {
    if (field.startsWith('filter_')) {
      values.filter_enabled = true;
      values.filter_by = 'TOTAL_POINTS';
      values.filter_where = 'LT';
    }
    values[field] = value;
  }).error;
  assert.equal(errorFor('filter_value', '9007199254740993').field, 'filter_value');
  assert.equal(errorFor('filter_value', '1e20').field, 'filter_value');
  assert.equal(errorFor('bet_delay', '9007199254740993').field, 'bet_delay');
  assert.equal(errorFor('points_limit', '9007199254740993').field, 'points_limit');
  assert.equal(errorFor('filter_value', '9007199254740991'), undefined);
  assert.equal(errorFor('filter_value', '1e15'), undefined);
});

test('a negative filter value is a number', () => {
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.filter_enabled = true;
    values.filter_by = 'ODDS_PERCENTAGE';
    values.filter_where = 'GT';
    values.filter_value = '-1.5';
  }), { settings: { bet: { filter_condition: { by: 'ODDS_PERCENTAGE', where: 'GT', value: -1.5 } } } });
});

test('out-of-range and unfinished numbers are refused with the field to fix', () => {
  const errorFor = (field, value, opened = settings()) => changesAfter(opened, (values) => {
    values[field] = value;
  }).error;
  assert.equal(errorFor('bet_percentage', '101').field, 'bet_percentage');
  assert.equal(errorFor('bet_percentage', '2.5').field, 'bet_percentage');
  // What the dialog reads for a number box's unfinished text (an empty box
  // hands the field back to the global defaults).
  assert.equal(errorFor('bet_percentage', 'not a number').field, 'bet_percentage');
  assert.equal(errorFor('bet_percentage_gap', '-1').field, 'bet_percentage_gap');
  assert.equal(errorFor('bet_max_points', '1e3.5').field, 'bet_max_points');
  assert.equal(errorFor('bet_max_points', '1.5e2'), undefined);
  assert.equal(errorFor('bet_minimum_points', '1e-1').field, 'bet_minimum_points');
  assert.equal(errorFor('bet_minimum_points', 'abc').field, 'bet_minimum_points');
  assert.equal(errorFor('points_limit', '-5').field, 'points_limit');
  assert.equal(errorFor('bet_delay', '-1').field, 'bet_delay');
  assert.equal(errorFor('bet_delay', '2', settings({}, { delay_mode: 'PERCENTAGE', delay: 0.5 })).field, 'bet_delay');
  assert.equal(errorFor('chat', 'SOMETIMES').field, 'chat');
  assert.equal(errorFor('bet_strategy', 'NUMBER_9').field, 'bet_strategy');
});

test('a delay that no longer fits a changed delay mode is refused', () => {
  const result = changesAfter(settings(), (values) => {
    values.bet_delay_mode = 'PERCENTAGE';
  });
  assert.equal(result.error.field, 'bet_delay');
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.bet_delay_mode = 'FROM_START';
  }), { settings: { bet: { delay_mode: 'FROM_START' } } });
});

test('the gift sub message must be one line that isn\'t empty', () => {
  const errorFor = (message) => changesAfter(settings(), (values) => {
    values.gift_sub_message = message;
  }).error;
  assert.equal(errorFor('   ').field, 'gift_sub_message');
  assert.equal(errorFor('a\nb').field, 'gift_sub_message');
  assert.equal(errorFor('a b').field, 'gift_sub_message');
  assert.equal(errorFor('x'.repeat(501)).field, 'gift_sub_message');
  assert.equal(errorFor('x'.repeat(500)), undefined);
  // Characters as Python counts them: each emoji is one.
  assert.equal(errorFor('😀'.repeat(500)), undefined);
  assert.equal(errorFor('😀'.repeat(501)).field, 'gift_sub_message');
});

test('a whole number may be typed in any form a number box takes', () => {
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.points_limit = '1e3';
    values.bet_max_points = '2000.0';
    values.bet_percentage = '1E1';
  }), { settings: { points_limit: 1000, bet: { percentage: 10, max_points: 2000 } } });
});

test('the gift sub message\'s placeholders must be ones the miner fills', () => {
  const errorFor = (message) => changesAfter(settings(), (values) => {
    values.gift_sub_message = message;
  }).error;
  ['Thanks {', 'Thanks }', '{gifter[name]}', '{gifter.upper}', '{0}', '{}', '{{gifter}', '{gifter}}', '{gifter!x}']
    .forEach((message) => assert.match(errorFor(message).message, /can't fill/, message));
  ['{gifter:1000}', '{gifter:>501}', '{gifter:.1000}', '{tier:x^9999}']
    .forEach((message) => assert.match(errorFor(message).message, /can't fill/, message));
  ['Thanks {gifter}!', '{{literal}} {channel} {tier}', 'Hi {unknown}', '{gifter:>12}', '{gifter!r}', '{gifté}', '{gifter:>500}']
    .forEach((message) => assert.equal(errorFor(message), undefined, message));
});

test('a value config.py holds that the form can\'t check is left alone unless touched', () => {
  // Say config.py sets percentage=150: a change elsewhere doesn't send it.
  const opened = settings({}, { percentage: 150 });
  assert.deepEqual(changesAfter(opened, (values) => {
    values.favorite = true;
  }), { settings: { favorite: true } });
  assert.equal(changesAfter(opened, (values) => {
    values.bet_percentage = '151';
  }).error.field, 'bet_percentage');
  assert.deepEqual(changesAfter(opened, (values) => {
    values.bet_percentage = '50';
  }), { settings: { bet: { percentage: 50 } } });
});

// Every bet field the global defaults can give, as "inherited" names them.
const INHERITABLE = [
  'bet.strategy', 'bet.percentage', 'bet.percentage_gap', 'bet.max_points', 'bet.minimum_points',
  'bet.stealth_mode', 'bet.delay_mode', 'bet.delay',
];

test('bet fields the streamer inherits open as inherited', () => {
  assert.deepEqual(
    STREAMER_SETTING_FORM.filter((item) => item.inherit).map((item) => `bet.${item.bet}`).sort(),
    [...INHERITABLE].sort(),
  );
  const values = streamerSettingsFormValues(settings(), [], INHERITABLE);
  // Lists on their Global default choice, boxes empty.
  assert.equal(values.bet_strategy, STREAMER_SETTING_INHERIT);
  assert.equal(values.bet_stealth_mode, STREAMER_SETTING_INHERIT);
  assert.equal(values.bet_delay_mode, STREAMER_SETTING_INHERIT);
  ['bet_percentage', 'bet_percentage_gap', 'bet_max_points', 'bet_minimum_points', 'bet_delay']
    .forEach((field) => assert.equal(values[field], '', field));
  // The others show the streamer's own values.
  const own = streamerSettingsFormValues(settings({}, { stealth_mode: true }), [], ['bet.strategy']);
  assert.equal(own.bet_strategy, STREAMER_SETTING_INHERIT);
  assert.equal(own.bet_percentage, '5');
  assert.equal(own.bet_stealth_mode, 'true');
  // Inherited from a global value the dashboard can't read, a field is
  // still shown as inherited.
  const unknown = streamerSettingsFormValues(settings(), ['bet.strategy', 'bet.delay'], ['bet.strategy', 'bet.delay']);
  assert.equal(unknown.bet_strategy, STREAMER_SETTING_INHERIT);
  assert.equal(unknown.bet_delay, '');
});

test('the global value an inherited field takes is shown, or unknown', () => {
  const field = (bet) => STREAMER_SETTING_FORM.find((item) => item.bet === bet);
  const defaults = { bet: { strategy: 'SMART', percentage: 5, stealth_mode: false, delay: 0.25 } };
  assert.equal(streamerInheritedText(field('strategy'), defaults, []), 'SMART');
  assert.equal(streamerInheritedText(field('percentage'), defaults, []), '5');
  assert.equal(streamerInheritedText(field('stealth_mode'), defaults, []), 'Off');
  assert.equal(streamerInheritedText(field('delay'), defaults, []), '0.25');
  assert.equal(streamerInheritedText(field('strategy'), defaults, ['bet.strategy']), null);
});

test('a bet field set for the streamer is handed back to the global defaults with null', () => {
  const result = changesAfter(settings({}, { strategy: 'HIGH_ODDS', stealth_mode: true }), (values) => {
    values.bet_strategy = STREAMER_SETTING_INHERIT;
    values.bet_percentage = '';
    values.bet_max_points = '  ';
    values.bet_stealth_mode = STREAMER_SETTING_INHERIT;
    values.bet_delay = '';
    values.bet_delay_mode = STREAMER_SETTING_INHERIT;
  }, { defaults: { bet: { delay_mode: 'FROM_END', delay: 6 } } });
  assert.deepEqual(result, {
    settings: {
      bet: { strategy: null, percentage: null, max_points: null, stealth_mode: null, delay_mode: null, delay: null },
    },
  });
});

test('an inherited bet field left alone sends nothing, and one set sends its value', () => {
  const context = { inherited: INHERITABLE, defaults: { bet: { delay_mode: 'FROM_END', delay: 6 } } };
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.favorite = true;
  }, context), { settings: { favorite: true } });
  // Changed and changed back: still nothing.
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.bet_strategy = 'SMART';
    values.bet_strategy = STREAMER_SETTING_INHERIT;
    values.bet_percentage = '';
  }, context), { settings: {} });
  // A value equal to the global one is the streamer's own from then on.
  assert.deepEqual(changesAfter(settings(), (values) => {
    values.bet_strategy = 'SMART';
    values.bet_percentage = '5';
    values.bet_stealth_mode = 'false';
    values.bet_delay = '6';
  }, context), { settings: { bet: { strategy: 'SMART', percentage: 5, stealth_mode: false, delay: 6 } } });
});

test('a delay or delay mode handed back is checked against the global one', () => {
  const opened = settings({}, { delay_mode: 'PERCENTAGE', delay: 0.5 });
  const context = (bet, defaultsUnknown = []) => ({ defaults: { bet }, defaultsUnknown });
  // The global delay of 6 seconds isn't a share of the window.
  let result = changesAfter(opened, (values) => {
    values.bet_delay = '';
  }, context({ delay_mode: 'FROM_END', delay: 6 }));
  assert.equal(result.error.field, 'bet_delay');
  assert.match(result.error.message, /global delay in config\.py is 6/);
  assert.deepEqual(changesAfter(opened, (values) => {
    values.bet_delay = '';
  }, context({ delay_mode: 'FROM_END', delay: 0.2 })), { settings: { bet: { delay: null } } });
  result = changesAfter(opened, (values) => {
    values.bet_delay = '';
  }, context({ delay_mode: 'FROM_END', delay: 0.2 }, ['bet.delay']));
  assert.match(result.error.message, /global delay in config\.py can't be read/);

  // The global PERCENTAGE mode doesn't take this streamer's 6 seconds.
  const seconds = settings({}, { delay_mode: 'FROM_END', delay: 6 });
  result = changesAfter(seconds, (values) => {
    values.bet_delay_mode = STREAMER_SETTING_INHERIT;
  }, context({ delay_mode: 'PERCENTAGE', delay: 0.5 }));
  assert.equal(result.error.field, 'bet_delay');
  assert.match(result.error.message, /global delay mode in config\.py is PERCENTAGE/);
  // An unreadable global mode takes a delay from 0 to 1 only.
  result = changesAfter(seconds, (values) => {
    values.bet_delay_mode = STREAMER_SETTING_INHERIT;
  }, context({ delay_mode: 'FROM_END', delay: 0.5 }, ['bet.delay_mode']));
  assert.match(result.error.message, /from 0 to 1, which fits any mode/);
  assert.deepEqual(changesAfter(seconds, (values) => {
    values.bet_delay_mode = STREAMER_SETTING_INHERIT;
    values.bet_delay = '0.5';
  }, context({ delay_mode: 'FROM_END', delay: 0.5 }, ['bet.delay_mode'])), {
    settings: { bet: { delay_mode: null, delay: 0.5 } },
  });
  // A delay the dashboard can't read can't go with a global PERCENTAGE mode.
  result = changesAfter(seconds, (values) => {
    values.bet_delay_mode = STREAMER_SETTING_INHERIT;
  }, { ...context({ delay_mode: 'PERCENTAGE', delay: 0.5 }), unknown: ['bet.delay'] });
  assert.equal(result.error.field, 'bet_delay');
});
