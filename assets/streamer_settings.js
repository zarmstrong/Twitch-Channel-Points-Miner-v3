// The Configure dialog of a configured streamer on the Config tab
// (assets/script.js), kept in its own file so
// tests/js/streamer-settings.test.js can drive it without a browser.
//
// GET /config gives each configured streamer the settings the miner runs it
// with: what its entry in config.py sets, and the rest from
// MINER_CONFIG["streamer_settings"] ("streamer_defaults") or the built-in
// defaults. Its "bet" holds the prediction settings the same way, field by
// field.
//
// Each streamer also lists its "unknown" settings, whose value config.py
// sets in a way the dashboard can't read (a variable, say), and its
// "locked" ones, which the dashboard can't change either.
// "streamer_defaults_unknown" lists those of the global defaults. A setting
// is named as in config.py, a bet field as "bet.<field>".
//
// Each streamer's "inherited" lists the bet fields its entry leaves to the
// global defaults. The dialog shows those as inherited: an empty box, or a
// list on its Global default choice (STREAMER_SETTING_INHERIT). Emptying a
// box or choosing that sends null, which hands the field back to the global
// defaults.
//
// The dialog works on the form's raw values: { name: value }, a checkbox's
// value being whether it is ticked (null when it shows an unknown value)
// and any other field's its text ('' for an unknown value). A save sends
// only the settings the user changed, so a setting config.py changed
// meanwhile, or one the streamer inherits, is left as it is.

var STREAMER_CHAT_PRESENCES = [
    ['ONLINE', 'While the streamer is online'],
    ['ALWAYS', 'Always'],
    ['OFFLINE', 'While the streamer is offline'],
    ['NEVER', 'Never']
];

var BET_STRATEGIES = [
    ['SMART', 'SMART: follow a clear majority, else the highest odds'],
    ['MOST_VOTED', 'MOST_VOTED: the outcome most users picked'],
    ['HIGH_ODDS', 'HIGH_ODDS: the outcome with the highest odds'],
    ['PERCENTAGE', 'PERCENTAGE: the outcome with the highest percentage'],
    ['SMART_MONEY', 'SMART_MONEY: the outcome with the largest single prediction'],
    ['NUMBER_1', 'NUMBER_1: always the 1st outcome (blue)'],
    ['NUMBER_2', 'NUMBER_2: always the 2nd outcome (pink)'],
    ['NUMBER_3', 'NUMBER_3: always the 3rd outcome'],
    ['NUMBER_4', 'NUMBER_4: always the 4th outcome'],
    ['NUMBER_5', 'NUMBER_5: always the 5th outcome'],
    ['NUMBER_6', 'NUMBER_6: always the 6th outcome'],
    ['NUMBER_7', 'NUMBER_7: always the 7th outcome'],
    ['NUMBER_8', 'NUMBER_8: always the 8th outcome']
];

var BET_DELAY_MODES = [
    ['FROM_END', 'FROM_END: before it closes'],
    ['FROM_START', 'FROM_START: after it opens'],
    ['PERCENTAGE', 'PERCENTAGE: share of the window']
];

var BET_FILTER_KEYS = [
    ['TOTAL_USERS', 'Total users'],
    ['TOTAL_POINTS', 'Total points'],
    ['DECISION_USERS', 'Users on the chosen outcome'],
    ['DECISION_POINTS', 'Points on the chosen outcome'],
    ['PERCENTAGE_USERS', 'Share of users on the chosen outcome (%)'],
    ['ODDS', 'Odds of the chosen outcome'],
    ['ODDS_PERCENTAGE', 'Odds percentage of the chosen outcome'],
    ['TOP_POINTS', 'Largest prediction on the chosen outcome']
];

var BET_FILTER_CONDITIONS = [
    ['GT', 'is greater than'],
    ['GTE', 'is at least'],
    ['LT', 'is less than'],
    ['LTE', 'is at most']
];

var BET_STEALTH_MODES = [
    ['true', 'On'],
    ['false', 'Off']
];

// A list's choice for a bet field the streamer takes from the global
// defaults. Lower case, so no enum member can be it.
var STREAMER_SETTING_INHERIT = 'inherit';

var GIFT_SUB_MESSAGE_MAX_LENGTH = 500;

// What a browser's number box reads as a number.
var STREAMER_NUMBER_TEXT = /^-?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$/;

function optionValues(options) {
    return options.map(function (option) { return option[0]; });
}

function settingError(field, message) {
    return { error: { field: field, message: message } };
}

function parseChoice(options, label) {
    return function (raw, field) {
        var value = raw[field];
        if (optionValues(options).indexOf(value) === -1) {
            return settingError(field, `Choose a ${label}.`);
        }
        return { value: value };
    };
}

function parseBoolean(raw, field) {
    return { value: raw[field] === true };
}

function parseStealthMode(raw, field) {
    if (optionValues(BET_STEALTH_MODES).indexOf(raw[field]) === -1) {
        return settingError(field, 'Choose whether stealth mode is on.');
    }
    return { value: raw[field] === 'true' };
}

// Whether a bet field's form value hands it back to the global defaults:
// its list's Global default choice, or, for a box, no text. (A list's
// empty value is its Unknown choice.)
function inheritChosen(raw, field, box) {
    var value = raw[field];
    if (box) return String(value == null ? '' : value).trim() === '';
    return value === STREAMER_SETTING_INHERIT;
}

// parse for a bet field the global defaults can give: null when the form
// hands it back to them. box: the field is a box rather than a list.
function orInherited(parse, box) {
    return function (raw, field, context) {
        return inheritChosen(raw, field, box) ? { value: null } : parse(raw, field, context);
    };
}

// A whole number from min to max (no max: unbounded) typed in field, in any
// form a number box takes (1e3 and 1000.0 are 1000).
function parseWhole(label, min, max) {
    return function (raw, field) {
        var value = parseNumberText(raw[field]);
        if (!Number.isSafeInteger(value) || value < min || (max !== undefined && value > max)) {
            return settingError(field, max === undefined
                ? `${label} must be a whole number of at least ${min}.`
                : `${label} must be a whole number from ${min} to ${max}.`);
        }
        return { value: value };
    };
}

function parseNumberText(text) {
    text = String(text == null ? '' : text).trim();
    var value = STREAMER_NUMBER_TEXT.test(text) ? Number(text) : NaN;
    // A whole number past 2^53 is already rounded: config.py would get
    // another number than the one typed.
    if (Number.isInteger(value) && !Number.isSafeInteger(value)) return null;
    return Number.isFinite(value) ? value : null;
}

// No limit is its own box: an empty limit box is a mistake, and one that
// shows an unknown limit is left alone.
function parsePointsLimit(raw, field) {
    if (raw.no_points_limit === true) return { value: null };
    return parseWhole('The points limit', 0)(raw, field);
}

function parseStreakOnly(raw) {
    if (raw.streak_only !== true) return { value: false };
    if (String(raw.streak_only_minutes == null ? '' : raw.streak_only_minutes).trim() === '') {
        return { value: true };
    }
    return parseWhole('The streak window', 1)(raw, 'streak_only_minutes');
}

function parseGiftSubMessage(raw, field) {
    var message = String(raw[field] == null ? '' : raw[field]);
    if (!message.trim()) return settingError(field, 'The gift sub message can\'t be empty.');
    // Characters as Python counts them: an emoji is one, not two.
    if (Array.from(message).length > GIFT_SUB_MESSAGE_MAX_LENGTH) {
        return settingError(field, `The gift sub message can be at most ${GIFT_SUB_MESSAGE_MAX_LENGTH} characters.`);
    }
    // The same characters the server refuses (_validate_gift_sub_message).
    if (/[\u0000-\u001f\u007f-\u009f\u2028\u2029]/.test(message)) {
        return settingError(field, 'The gift sub message must be a single line.');
    }
    if (!fillableTemplate(message)) {
        return settingError(field, 'The gift sub message has a { or } the miner can\'t fill. Use {gifter}, {channel} or {tier}, and {{ or }} for a brace.');
    }
    return { value: message };
}

// Whether the miner's str.format fills the template rather than sending the
// default message: only plain {name} placeholders, with {{ and }} for
// braces. The server checks the rest (a format spec Python refuses, say).
function fillableTemplate(message) {
    var parts = message.match(/\{\{|\}\}|\{[^{}]*\}|[{}]/g) || [];
    return parts.every(function (part) {
        if (part === '{{' || part === '}}') return true;
        if (!/^\{[\p{L}_][\p{L}\p{N}_]*(?:![rsa])?(?::[^{}]*)?\}$/u.test(part)) return false;
        // No width or precision past the message's own length.
        var spec = part.indexOf(':') === -1 ? '' : part.slice(part.indexOf(':'));
        return (spec.match(/\d+/g) || []).every(function (number) {
            return Number(number) <= GIFT_SUB_MESSAGE_MAX_LENGTH;
        });
    });
}

function defaultBet(defaults) {
    var bet = defaults && typeof defaults === 'object' ? defaults.bet : null;
    return bet && typeof bet === 'object' ? bet : {};
}

// The delay mode the form's values give: { mode }, the global one (with
// inherited) when the form hands it back to the global defaults, or
// { unknown: true } when the dashboard can't read that one. context as for
// streamerSettingsChanges().
function streamerDelayMode(raw, context) {
    if (raw.bet_delay_mode !== STREAMER_SETTING_INHERIT) return { mode: raw.bet_delay_mode };
    context = context || {};
    if (listed(context.defaultsUnknown, 'bet.delay_mode')) return { unknown: true };
    var mode = defaultBet(context.defaults).delay_mode;
    return { mode: typeof mode === 'string' ? mode : 'FROM_END', inherited: true };
}

// A delay from 0 to 1 fits any delay mode; a larger one, any but
// PERCENTAGE. An empty box hands the delay back to the global defaults,
// whose delay is checked the same way.
function parseDelay(raw, field, context) {
    context = context || {};
    var mode = streamerDelayMode(raw, context);
    var share = mode.unknown || mode.mode === 'PERCENTAGE';
    var unknownMode = 'The global delay mode in config.py can\'t be read here, so enter a delay from 0 to 1, which fits any mode, or choose a delay mode.';
    if (inheritChosen(raw, field, true)) {
        if (!share) return { value: null };
        if (listed(context.defaultsUnknown, 'bet.delay')) {
            return settingError(field, 'The global delay in config.py can\'t be read here, so enter a delay to go with this delay mode.');
        }
        var inherited = defaultBet(context.defaults).delay;
        if (typeof inherited === 'number' && inherited >= 0 && inherited <= 1) return { value: null };
        return settingError(field, mode.unknown
            ? unknownMode
            : `With the PERCENTAGE delay mode, the delay is a share of the window from 0 to 1, but the global delay in config.py is ${inherited}. Enter a delay.`);
    }
    var value = parseNumberText(raw[field]);
    if (value === null || value < 0 || (share && value > 1)) {
        if (value !== null && value >= 0 && mode.unknown) return settingError(field, unknownMode);
        if (!share) return settingError(field, 'The delay must be a number of seconds of at least 0.');
        return settingError(field, mode.inherited
            ? 'The global delay mode in config.py is PERCENTAGE, so the delay is a share of the window from 0 to 1.'
            : 'With the PERCENTAGE delay mode, the delay is a share of the window from 0 to 1.');
    }
    return { value: value };
}

function parseFilter(raw) {
    if (raw.filter_enabled !== true) return { value: null };
    if (optionValues(BET_FILTER_KEYS).indexOf(raw.filter_by) === -1) {
        return settingError('filter_by', 'Choose what the filter compares.');
    }
    if (optionValues(BET_FILTER_CONDITIONS).indexOf(raw.filter_where) === -1) {
        return settingError('filter_where', 'Choose how the filter compares.');
    }
    var value = parseNumberText(raw.filter_value);
    if (value === null) return settingError('filter_value', 'The filter value must be a number.');
    return { value: { by: raw.filter_by, where: raw.filter_where, value: value } };
}

// Each setting the dialog edits: its name in config.py (bet: in the bet),
// the form fields it is read from (the first is the one an error points
// at), and how to read it. Only the fields' own form values are read, plus
// bet_delay_mode for the delay, so a change to another field doesn't make a
// setting count as changed. own, when given, are the fields that show the
// setting itself; the others only change how it is read. inherit: the
// global defaults can give the bet field, and the form can hand it back
// to them.
var STREAMER_SETTING_FORM = [
    { name: 'favorite', fields: ['favorite'], parse: parseBoolean },
    { name: 'watch_streak', fields: ['watch_streak'], parse: parseBoolean },
    { name: 'streak_only', fields: ['streak_only', 'streak_only_minutes'], parse: parseStreakOnly },
    { name: 'points_limit', fields: ['points_limit', 'no_points_limit'], parse: parsePointsLimit },
    { name: 'claim_drops', fields: ['claim_drops'], parse: parseBoolean },
    { name: 'claim_moments', fields: ['claim_moments'], parse: parseBoolean },
    { name: 'follow_raid', fields: ['follow_raid'], parse: parseBoolean },
    { name: 'community_goals', fields: ['community_goals'], parse: parseBoolean },
    { name: 'chat', fields: ['chat'], parse: parseChoice(STREAMER_CHAT_PRESENCES, 'chat presence') },
    { name: 'gift_sub_thanks', fields: ['gift_sub_thanks'], parse: parseBoolean },
    { name: 'gift_sub_message', fields: ['gift_sub_message'], parse: parseGiftSubMessage },
    { name: 'make_predictions', fields: ['make_predictions'], parse: parseBoolean },
    { bet: 'strategy', fields: ['bet_strategy'], inherit: true, parse: orInherited(parseChoice(BET_STRATEGIES, 'strategy')) },
    { bet: 'percentage', fields: ['bet_percentage'], inherit: true, box: true, parse: orInherited(parseWhole('The percentage', 0, 100), true) },
    { bet: 'percentage_gap', fields: ['bet_percentage_gap'], inherit: true, box: true, parse: orInherited(parseWhole('The percentage gap', 0, 100), true) },
    { bet: 'max_points', fields: ['bet_max_points'], inherit: true, box: true, parse: orInherited(parseWhole('The maximum points', 0), true) },
    { bet: 'minimum_points', fields: ['bet_minimum_points'], inherit: true, box: true, parse: orInherited(parseWhole('The minimum balance', 0), true) },
    { bet: 'stealth_mode', fields: ['bet_stealth_mode'], inherit: true, parse: orInherited(parseStealthMode) },
    { bet: 'delay_mode', fields: ['bet_delay_mode'], inherit: true, parse: orInherited(parseChoice(BET_DELAY_MODES, 'delay mode')) },
    { bet: 'delay', fields: ['bet_delay', 'bet_delay_mode'], own: ['bet_delay'], inherit: true, box: true, parse: parseDelay },
    {
        bet: 'filter_condition',
        fields: ['filter_enabled', 'filter_by', 'filter_where', 'filter_value'],
        parse: parseFilter
    }
];

function settingKey(setting) {
    return setting.bet ? `bet.${setting.bet}` : setting.name;
}

function ownFields(setting) {
    return setting.own || setting.fields;
}

function listed(list, item) {
    return Array.isArray(list) && list.indexOf(item) !== -1;
}

// The form fields that show the settings keys names (a streamer's
// "unknown" or "locked" list).
function streamerSettingsFieldsOf(keys) {
    var fields = [];
    STREAMER_SETTING_FORM.forEach(function (setting) {
        if (listed(keys, settingKey(setting))) fields = fields.concat(ownFields(setting));
    });
    return fields;
}

function numberText(value) {
    return typeof value === 'number' && Number.isFinite(value) ? String(value) : '';
}

// The form's raw values for a streamer's settings, as GET /config gives
// them, with those of the settings unknown names left unknown and those
// inherited names (bet fields) shown as inherited. An inherited field
// whose global value is unknown is still shown as inherited: that is what
// the streamer has.
function streamerSettingsFormValues(settings, unknown, inherited) {
    var values = knownFormValues(settings);
    var inheritedFields = [];
    STREAMER_SETTING_FORM.forEach(function (setting) {
        if (!setting.inherit || !listed(inherited, settingKey(setting))) return;
        var field = ownFields(setting)[0];
        values[field] = setting.box ? '' : STREAMER_SETTING_INHERIT;
        inheritedFields.push(field);
    });
    streamerSettingsFieldsOf(unknown).forEach(function (field) {
        if (inheritedFields.indexOf(field) !== -1) return;
        values[field] = typeof values[field] === 'boolean' ? null : '';
    });
    return values;
}

// The global defaults' value of a setting the form can hand back to them
// (a STREAMER_SETTING_FORM item with inherit), as the dialog shows it, or
// null when the dashboard can't read it.
function streamerInheritedText(setting, defaults, defaultsUnknown) {
    if (listed(defaultsUnknown, settingKey(setting))) return null;
    var value = defaultBet(defaults)[setting.bet];
    if (setting.bet === 'stealth_mode') return value === true ? 'On' : 'Off';
    if (typeof value === 'number') return numberText(value) || null;
    return typeof value === 'string' ? value : null;
}

function knownFormValues(settings) {
    settings = settings && typeof settings === 'object' ? settings : {};
    var bet = settings.bet && typeof settings.bet === 'object' ? settings.bet : {};
    var streak = settings.streak_only;
    var customWindow = typeof streak === 'number' && Number.isInteger(streak) && streak > 0;
    var filter = bet.filter_condition && typeof bet.filter_condition === 'object' ? bet.filter_condition : null;
    return {
        favorite: settings.favorite === true,
        watch_streak: settings.watch_streak === true,
        streak_only: streak === true || customWindow,
        streak_only_minutes: customWindow ? String(streak) : '',
        points_limit: numberText(settings.points_limit),
        no_points_limit: settings.points_limit === null || settings.points_limit === undefined,
        claim_drops: settings.claim_drops === true,
        claim_moments: settings.claim_moments === true,
        follow_raid: settings.follow_raid === true,
        community_goals: settings.community_goals === true,
        chat: typeof settings.chat === 'string' ? settings.chat : 'ONLINE',
        gift_sub_thanks: settings.gift_sub_thanks === true,
        gift_sub_message: typeof settings.gift_sub_message === 'string' ? settings.gift_sub_message : '',
        make_predictions: settings.make_predictions === true,
        bet_strategy: typeof bet.strategy === 'string' ? bet.strategy : 'SMART',
        bet_percentage: numberText(bet.percentage),
        bet_percentage_gap: numberText(bet.percentage_gap),
        bet_max_points: numberText(bet.max_points),
        bet_minimum_points: numberText(bet.minimum_points),
        bet_stealth_mode: bet.stealth_mode === true ? 'true' : 'false',
        bet_delay_mode: typeof bet.delay_mode === 'string' ? bet.delay_mode : 'FROM_END',
        bet_delay: numberText(bet.delay),
        filter_enabled: filter !== null,
        filter_by: filter && typeof filter.by === 'string' ? filter.by : 'TOTAL_USERS',
        filter_where: filter && typeof filter.where === 'string' ? filter.where : 'GT',
        filter_value: filter ? numberText(filter.value) : ''
    };
}

// Whether the bet filter can't be turned off for one streamer: a streamer's
// filter of None takes the one MINER_CONFIG["streamer_settings"] sets (or
// may set, when the dashboard can't read it).
function streamerFilterLocked(defaults, defaultsUnknown) {
    var bet = defaults && typeof defaults === 'object' && defaults.bet;
    return Boolean(bet && typeof bet === 'object' && bet.filter_condition)
        || listed(defaultsUnknown, 'bet.filter_condition');
}

// The points limit a streamer gets when its own is None: a number, null for
// none, or undefined when the dashboard can't read it.
function streamerInheritedPointsLimit(defaults, defaultsUnknown) {
    if (listed(defaultsUnknown, 'points_limit')) return undefined;
    var limit = defaults && typeof defaults === 'object' ? defaults.points_limit : null;
    return typeof limit === 'number' ? limit : null;
}

function changedParts(before, after) {
    var parts = {};
    Object.keys(after).forEach(function (part) {
        if (!sameSetting(before[part], after[part])) parts[part] = after[part];
    });
    return parts;
}

function sameSetting(first, second) {
    return JSON.stringify(first) === JSON.stringify(second);
}

// What a save sends for the form's values, raw, given those it opened with,
// initial: { settings } with the settings the user changed (the bet ones in
// settings.bet), or { error: { field, message } } for the first changed
// setting that isn't valid. context: the streamer's unknown settings and
// the global defaults ({ unknown, defaults, defaultsUnknown }), and
// optionally initialUnknown, the unknown settings initial was read with
// when config.py has changed since (unknown then checks the save).
function streamerSettingsChanges(initial, raw, context) {
    context = context || {};
    var initialUnknown = context.initialUnknown || context.unknown;
    var settings = {};
    for (var index = 0; index < STREAMER_SETTING_FORM.length; index += 1) {
        var setting = STREAMER_SETTING_FORM[index];
        // What initial holds depends on what was unknown when it was read.
        var unknown = listed(initialUnknown, settingKey(setting));
        // An unknown value has nothing to be read against: it changes only
        // when the user fills in its own fields.
        var touched = (unknown ? ownFields(setting) : setting.fields).some(function (field) {
            return !sameSetting(initial[field], raw[field]);
        });
        if (!touched) continue;
        var parsed = setting.parse(raw, setting.fields[0], context);
        if (parsed.error) return parsed;
        var before = unknown ? { error: true } : setting.parse(initial, setting.fields[0], context);
        // A value config.py holds that the dialog can't read the same way
        // (say a percentage over 100) counts as changed once it is touched.
        if (!before.error && sameSetting(before.value, parsed.value)) continue;
        if (setting.bet === 'filter_condition' && !before.error && before.value && parsed.value) {
            // Only the parts changed: the server keeps the others as
            // config.py has them when it saves.
            parsed = { value: changedParts(before.value, parsed.value) };
        }
        if (setting.bet) {
            settings.bet = settings.bet || {};
            settings.bet[setting.bet] = parsed.value;
        } else {
            settings[setting.name] = parsed.value;
        }
    }
    var error = combinationError(settings, context);
    return error ? settingError(error[0], error[1]) : { settings: settings };
}

// The [field, message] of a change that the rest of the settings don't
// allow, or null.
function combinationError(settings, context) {
    var inherited = streamerInheritedPointsLimit(context.defaults, context.defaultsUnknown);
    if (Object.prototype.hasOwnProperty.call(settings, 'points_limit')
        && settings.points_limit === null && inherited !== null) {
        // A streamer's limit of None takes the global one.
        return ['no_points_limit', inherited === undefined
            ? 'The global streamer_settings in config.py may set a points limit, so it can\'t be removed for one streamer. Enter a limit instead.'
            : `The global streamer_settings in config.py set a points limit of ${inherited}, so it can't be removed for one streamer. Enter a limit instead.`];
    }
    var bet = settings.bet || {};
    var has = function (name) { return Object.prototype.hasOwnProperty.call(bet, name); };
    if (has('filter_condition') && bet.filter_condition === null
        && streamerFilterLocked(context.defaults, context.defaultsUnknown)) {
        // A streamer's filter of None takes the global one.
        return ['filter_enabled', 'The global streamer_settings in config.py set a filter, or may, so it can\'t be turned off for one streamer. Change that filter in config.py instead.'];
    }
    if (has('delay') && !has('delay_mode') && listed(context.unknown, 'bet.delay_mode')) {
        return ['bet_delay_mode', 'The delay mode in config.py can\'t be read here, so choose one to go with the delay.'];
    }
    if (bet.delay_mode === 'PERCENTAGE' && !has('delay') && listed(context.unknown, 'bet.delay')) {
        return ['bet_delay', 'The delay in config.py can\'t be read here, so enter a share of the window from 0 to 1 to go with the PERCENTAGE delay mode.'];
    }
    if (has('delay_mode') && bet.delay_mode === null && !has('delay') && listed(context.unknown, 'bet.delay')) {
        // Handed back to the global defaults, whose mode may be PERCENTAGE.
        var mode = streamerDelayMode({ bet_delay_mode: STREAMER_SETTING_INHERIT }, context);
        if (mode.unknown || mode.mode === 'PERCENTAGE') {
            return ['bet_delay', 'The delay in config.py can\'t be read here, so enter a delay to go with the global delay mode.'];
        }
    }
    return null;
}

if (typeof module === 'object' && module.exports) {
    module.exports = {
        BET_DELAY_MODES: BET_DELAY_MODES,
        BET_FILTER_CONDITIONS: BET_FILTER_CONDITIONS,
        BET_FILTER_KEYS: BET_FILTER_KEYS,
        BET_STEALTH_MODES: BET_STEALTH_MODES,
        BET_STRATEGIES: BET_STRATEGIES,
        STREAMER_CHAT_PRESENCES: STREAMER_CHAT_PRESENCES,
        STREAMER_SETTING_FORM: STREAMER_SETTING_FORM,
        STREAMER_SETTING_INHERIT: STREAMER_SETTING_INHERIT,
        streamerDelayMode: streamerDelayMode,
        streamerFilterLocked: streamerFilterLocked,
        streamerInheritedText: streamerInheritedText,
        streamerInheritedPointsLimit: streamerInheritedPointsLimit,
        streamerSettingsChanges: streamerSettingsChanges,
        streamerSettingsFieldsOf: streamerSettingsFieldsOf,
        streamerSettingsFormValues: streamerSettingsFormValues
    };
}
