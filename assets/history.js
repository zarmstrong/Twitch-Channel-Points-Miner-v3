/**
 * Optional History tab for the analytics dashboard.
 *
 * This file is self-contained on purpose: it injects its own tab button and
 * panel, wraps the existing switchDashboardTab() rather than editing it, and
 * only talks to the /history/* blueprint owned by the fork.  That keeps the
 * upstream dashboard diff to the two asset tags in charts.html.
 */
(function () {
    'use strict';

    var REFRESH_MS = 60000;
    // How often the Config tab re-reads the analytics import: while it
    // runs, otherwise (a streamer added later shows the button again), and
    // after a failed read.
    var IMPORT_POLL_MS = 5000;
    var IMPORT_IDLE_MS = 30000;
    var IMPORT_RETRY_MS = 15000;
    var REQUEST_TIMEOUT_MS = 30000;
    // How long the Streamers box's list of every streamer is reused by
    // timed refreshes before it is read again (it reads every History
    // table); Refresh and any selection change read it at once.
    var ALL_STREAMERS_MAX_AGE_MS = 5 * 60 * 1000;
    var DAY_OPTIONS = [7, 30, 90, 365];
    var numberFormat = new Intl.NumberFormat();

    // Node loads this file only for the delete flow's decisions, the
    // import note, the Import button, the streamer lists' markup and when
    // the list of every streamer is read again (tested in tests/js/); the
    // tab itself needs a browser.
    if (typeof window === 'undefined') {
        if (typeof module === 'object' && module.exports) {
            module.exports = {
                ALL_STREAMERS_MAX_AGE_MS: ALL_STREAMERS_MAX_AGE_MS,
                REQUEST_TIMEOUT_MS: REQUEST_TIMEOUT_MS,
                allStreamersBoxHtml: allStreamersBoxHtml,
                allStreamersFetchNeeded: allStreamersFetchNeeded,
                allStreamersHtml: allStreamersHtml,
                deleteButtonState: deleteButtonState,
                eventsHtml: eventsHtml,
                streamersScopeLine: streamersScopeLine,
                detailMessageFor: detailMessageFor,
                createImportControl: createImportControl,
                importControlState: importControlState,
                importPollDelay: importPollDelay,
                dropItemText: dropItemText,
                gameLabel: gameLabel,
                gamesNoteText: gamesNoteText,
                importNoteText: importNoteText,
                markHistoryStale: markHistoryStale,
                runDelete: runDelete
            };
        }
        return;
    }

    var state = {
        days: 30,
        streamer: '',
        // What the Streamers box lists: 'window' (active in the window) or
        // 'all' (every streamer with History, see streamersScopeLine).
        streamerScope: 'window',
        sessionKind: 'watch',
        // The game the drops list is narrowed to ('' for every game).
        dropGame: '',
        visible: false,
        // The refresh in flight, if any.  Each selection change replaces it,
        // and only the current one may render.
        request: null,
        loadedAt: 0,
        loadedKey: '',
        // The last list of every streamer read ({ payload, fetchedAt }), or
        // null; see allStreamersFetchNeeded.
        allStreamers: null,
        timer: null,
        // The one pending retry while History is starting.
        retryTimer: null,
        charts: {},
        lastDaily: null,
        chartThemeStale: false,
        detailStreamer: '',
        detailRequest: null,
        // The delete waiting for its answer, if any ({ streamer }); one
        // runs at a time.  lastDelete is the newest delete started: only
        // its answer may change what the tab says.
        deleting: null,
        lastDelete: null,
        // { streamer, text }: why the last delete failed, shown in that
        // streamer's drill-down until it is closed or retried.
        detailMessage: null,
        // Shown with the status of the next refresh that completes.
        notice: ''
    };

    // The Windows desktop shell authenticates this page through a token on
    // its URL; the jQuery prefilter in charts.html adds it to $.ajax calls,
    // and History's own requests add it the same way.
    var shellToken = (function () {
        try {
            return new URLSearchParams(window.location.search).get('shell_token') || '';
        } catch (error) {
            return '';
        }
    }());

    function byId(id) {
        return document.getElementById(id);
    }

    function escapeHtml(value) {
        return String(value === null || value === undefined ? '' : value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#039;');
    }

    function formatNumber(value) {
        var number = Number(value);
        return Number.isFinite(number) ? numberFormat.format(Math.round(number)) : '0';
    }

    function formatSigned(value) {
        var number = Number(value) || 0;
        return (number > 0 ? '+' : '') + formatNumber(number);
    }

    // A total the API did not report is shown as unknown, not as zero.
    function formatKnown(value, format) {
        return value === null || value === undefined ? '—' : format(value);
    }

    function formatDuration(seconds) {
        var total = Math.max(0, Math.round(Number(seconds) || 0));
        if (total < 60) return total + 's';
        var minutes = Math.floor(total / 60);
        var hours = Math.floor(minutes / 60);
        minutes = minutes % 60;
        if (hours <= 0) return minutes + 'm';
        return hours + 'h ' + String(minutes).padStart(2, '0') + 'm';
    }

    function formatHours(value) {
        var hours = Number(value);
        if (!Number.isFinite(hours)) return '0h';
        // Keep chart axis labels readable: at most two decimals, no float noise.
        return String(Number(hours.toFixed(2))) + 'h';
    }

    // Durations of what is still running are measured against the server's
    // clock, like the sessions list; the browser's clock may differ.
    function serverNow(payload) {
        var now = Number(payload && payload.generated_at);
        return Number.isFinite(now) && now > 0 ? now : Date.now() / 1000;
    }

    function formatTime(timestamp) {
        var value = Number(timestamp);
        if (!Number.isFinite(value) || value <= 0) return '—';
        return new Date(value * 1000).toLocaleString();
    }

    // What the tab says about days imported from the analytics data
    // (overview.imported_before, a Unix time), or '' when nothing was.
    function importNoteText(overview, formatDate) {
        var before = Number(overview && overview.imported_before);
        if (!Number.isFinite(before) || before <= 0) return '';
        return 'History before ' + formatDate(before) + ' was imported from ' +
            'the analytics data: it has points and predictions only, without ' +
            'watch time or live sessions.';
    }

    // A game row's name.  Drops without a game are quests (Twitch gives
    // them none) or, rarely, a drop whose campaign named none.
    function gameLabel(item) {
        if (item && item.game) return String(item.game);
        if (item && item.drops > 0 && item.quests === item.drops) return 'Quests (no game)';
        return 'No game';
    }

    // What a claimed drop gave: its rewards, or its name when Twitch sent
    // none.
    function dropItemText(drop) {
        var benefits = (drop && drop.benefits) || [];
        var name = (drop && drop.name) || '';
        if (!benefits.length) return name || 'Drop';
        var text = benefits.join(', ');
        return name && benefits.indexOf(name) === -1 ? text + ' (' + name + ')' : text;
    }

    // Says from when watch time and points have a game, if not from the
    // start (History kept watch time before it recorded games).
    function gamesNoteText(payload, formatDate) {
        var since = payload && payload.games_since;
        if (since === null || since === undefined) return '';
        return 'Watch time and points are counted per game from ' + formatDate(since) +
            ', when History started recording games.';
    }

    // A streamer's name as a link that opens their drill-down (and from
    // there, Delete history).
    function streamerLink(name) {
        return '<a href="#" data-history-streamer="' + escapeHtml(name) + '">' +
            escapeHtml(name) + '</a>';
    }

    // The line above the Streamers table that switches between the
    // streamers active in the window ('window') and every streamer with
    // History ('all'): a streamer last seen before the longest window, or
    // with only events, is listed only by the second.
    function streamersScopeLine(scope) {
        return scope === 'all'
            ? '<p class="history-summary-line">Every streamer with History, whatever the window. ' +
                'Open one to see or delete it · ' +
                '<a href="#" data-history-streamers-scope="window">show this window only</a></p>'
            : '<p class="history-summary-line">Streamers active in this window · ' +
                '<a href="#" data-history-streamers-scope="all">show every streamer with History</a></p>';
    }

    // The all-time list (GET /history/streamers/all): each name opens the
    // drill-down.  format turns a Unix time into text.  selected is the
    // Streamer filter ('' for none): like the window's list, the box then
    // shows only that streamer's row.
    function allStreamersHtml(payload, format, selected) {
        var items = (payload && payload.streamers) || [];
        if (selected) {
            items = items.filter(function (item) {
                return sameStreamer(item.streamer, selected);
            });
            if (!items.length) {
                return '<p class="history-empty">The Streamer filter is set to ' +
                    escapeHtml(selected) + ', who has no History.</p>';
            }
        }
        if (!items.length) {
            return '<p class="history-empty">No streamer has History.</p>';
        }
        var rows = items.map(function (item) {
            return '<tr><td>' + streamerLink(item.streamer) + '</td>' +
                '<td class="history-muted">' + escapeHtml(format(item.last_seen)) + '</td></tr>';
        }).join('');
        return '<table class="table is-fullwidth is-narrow is-hoverable history-table">' +
            '<thead><tr><th>Streamer</th><th>Last seen</th></tr></thead>' +
            '<tbody>' + rows + '</tbody></table>';
    }

    // The Streamers box while it lists every streamer.  result is
    // { payload } (GET /history/streamers/all's body) or { error } (why
    // that one request failed): the other panels still render, and the
    // scope line stays so the box can go back to the window's list.
    function allStreamersBoxHtml(result, format, selected) {
        var line = streamersScopeLine('all');
        if (result && result.error) {
            var message = String(result.error).replace(/[\s.]+$/, '');
            return line + '<div class="notification is-danger is-light" role="alert">' +
                'Could not load every streamer: ' + escapeHtml(message) +
                '. Try Refresh.</div>';
        }
        return line + allStreamersHtml(result && result.payload, format, selected);
    }

    // Whether a refresh reads GET /history/streamers/all again rather than
    // reusing cache ({ payload, fetchedAt }, or null when there is none):
    // only while the box lists every streamer, and then on Refresh or a
    // selection change (replace), when nothing is cached, or once the copy
    // is ALL_STREAMERS_MAX_AGE_MS old.  The list reads every History table,
    // so the minute's timed refresh doesn't ask for it each time.
    function allStreamersFetchNeeded(scope, cache, replace, now) {
        if (scope !== 'all') return false;
        if (replace || !cache) return true;
        return now - cache.fetchedAt >= ALL_STREAMERS_MAX_AGE_MS;
    }

    // History changed (a delete here or on the Points tab): the next
    // refresh reads everything again, even a timed one or the one
    // showHistory() starts.
    function markHistoryStale(s) {
        s.loadedAt = 0;
        s.loadedKey = '';
        s.allStreamers = null;
    }

    // The Recent events list; each streamer's name opens their drill-down.
    function eventsHtml(items, format) {
        if (!items || !items.length) {
            return '<p class="history-empty">No events recorded in this window.</p>';
        }
        return items.map(function (item) {
            return '<div class="history-event">' +
                '<span class="tag history-event-tag history-event-' +
                escapeHtml(item.type) + '">' + escapeHtml(eventLabel(item.type)) + '</span>' +
                '<span class="history-event-streamer">' +
                (item.streamer ? streamerLink(item.streamer) : '') + '</span>' +
                '<span class="history-event-label">' + escapeHtml(item.label || '') + '</span>' +
                '<span class="history-event-time">' + escapeHtml(format(item.ts)) + '</span>' +
                '</div>';
        }).join('');
    }

    // What the Config tab's History box shows for the analytics import:
    // status is GET /history/import's body, or null when History can't be
    // asked.  showButton is false once the import has been done, and while
    // it runs; polling is true while it runs.
    function importControlState(status) {
        if (!status) {
            return {
                text: 'History is not running, so the analytics data cannot be imported now.',
                showButton: false,
                polling: false
            };
        }
        if (status.complete === true) {
            return {
                text: 'The existing analytics data has been imported.',
                showButton: false,
                polling: false
            };
        }
        var waiting = Number(status.streamers_waiting);
        // 0 streamers left while the import isn't complete: only the Drops
        // data is left, which isn't counted in streamers.
        var known = status.streamers_waiting !== null &&
            status.streamers_waiting !== undefined && Number.isFinite(waiting) &&
            waiting > 0;
        var left = known
            ? ' ' + numberFormat.format(waiting) + (waiting === 1 ? ' streamer' : ' streamers') + ' left.'
            : '';
        if (status.requested === true || status.automatic === true) {
            // Neither moves until History's thread can import again, so the
            // box reads at the idle interval.
            if (status.failing === true) {
                return {
                    text: 'The import of the existing analytics data is retrying after an error; ' +
                        'the miner\'s log has the details.' + left,
                    showButton: false,
                    polling: false
                };
            }
            if (status.waiting_for_journal === true) {
                return {
                    text: 'The import of the existing analytics data starts once History ' +
                        'has recorded the miner\'s first entry.' + left,
                    showButton: false,
                    polling: false
                };
            }
            return {
                text: 'Importing the existing analytics data…' + left,
                showButton: false,
                polling: true
            };
        }
        return {
            text: known
                ? 'The analytics data of ' + numberFormat.format(waiting) +
                    (waiting === 1 ? ' streamer has' : ' streamers have') + ' not been imported.'
                : 'The existing analytics data has not been imported.',
            showButton: true,
            polling: false
        };
    }

    // Milliseconds until the Config tab reads the import status again.
    function importPollDelay(view, failed) {
        if (failed) return IMPORT_RETRY_MS;
        return view && view.polling ? IMPORT_POLL_MS : IMPORT_IDLE_MS;
    }

    // The Config tab's import box, while the tab is visible.  deps:
    //   fetchStatus()       GET /history/import; a Promise of its body,
    //                       optionally with abort() to stop the request
    //   postImport()        POST /history/import; the same
    //   render(view)        shows importControlState()'s view
    //   setTimer(fn, ms) / clearTimer(id)
    // Only the newest read or start may render.  A request that hasn't
    // answered within REQUEST_TIMEOUT_MS counts as failed.
    function createImportControl(deps) {
        // starting: the id of the start waiting for its answer, or 0.
        var control = { visible: false, timer: null, request: 0, starting: 0 };

        // Settles once: with the answer, or with a timeout error.
        function bounded(promise) {
            return new Promise(function (resolve, reject) {
                var settled = false;
                var timeout = deps.setTimer(function () {
                    if (settled) return;
                    settled = true;
                    if (typeof promise.abort === 'function') {
                        try { promise.abort(); } catch (error) { /* ignore */ }
                    }
                    reject(new Error('History did not respond in time.'));
                }, REQUEST_TIMEOUT_MS);
                promise.then(function (value) {
                    if (settled) return;
                    settled = true;
                    deps.clearTimer(timeout);
                    resolve(value);
                }, function (error) {
                    if (settled) return;
                    settled = true;
                    deps.clearTimer(timeout);
                    reject(error);
                });
            });
        }

        // Replaces the pending read with one after ms (none for null).
        function schedule(ms) {
            if (control.timer !== null) deps.clearTimer(control.timer);
            control.timer = null;
            if (!control.visible || ms === null) return;
            control.timer = deps.setTimer(function () {
                control.timer = null;
                control.load();
            }, ms);
        }

        function errorText(error) {
            return error && error.message ? error.message : String(error);
        }

        control.show = function () {
            control.visible = true;
            return control.load();
        };

        control.hide = function () {
            control.visible = false;
            control.request += 1;
            schedule(null);
        };

        // Read again after ms (a change the miner hasn't loaded yet).
        control.later = function (ms) {
            if (!control.starting) schedule(ms);
        };

        control.load = function () {
            // A read sent before a start's answer could show the import as
            // not requested yet; the start's answer is read instead.
            if (control.starting) return Promise.resolve();
            var id = ++control.request;
            return bounded(deps.fetchStatus()).then(function (status) {
                if (id !== control.request) return;
                var view = importControlState(status);
                deps.render(view);
                schedule(importPollDelay(view, false));
            }, function (error) {
                if (id !== control.request) return;
                var view = importControlState(null);
                if (error) view.text = errorText(error);
                deps.render(view);
                schedule(importPollDelay(view, true));
            });
        };

        control.start = function () {
            // The button is on the Config tab, so it is visible.
            control.visible = true;
            var id = ++control.request;
            control.starting = id;
            schedule(null);
            deps.render({ text: 'Starting the import…', showButton: false, polling: false });

            function finished() {
                if (control.starting === id) control.starting = 0;
                if (id === control.request) return true;
                // Superseded (the tab was left and opened again): read the
                // status now that the start has its answer.
                if (control.visible) control.load();
                return false;
            }

            return bounded(deps.postImport()).then(function (status) {
                if (!finished()) return;
                var view = importControlState(status);
                deps.render(view);
                schedule(importPollDelay(view, false));
            }, function (error) {
                if (!finished()) return;
                // Whether History can still import is unknown: the next
                // read decides whether the button comes back.
                deps.render({
                    text: 'Unable to start the import: ' + errorText(error),
                    showButton: false,
                    polling: false
                });
                schedule(IMPORT_POLL_MS);
            });
        };

        return control;
    }

    function formatDay(day) {
        return String(day || '').slice(5);
    }

    function reasonLabel(reason) {
        var labels = {
            points: 'points',
            streak: 'streak',
            drops: 'drops',
            badge: 'badge'
        };
        return labels[reason] || reason || 'points';
    }

    function eventLabel(type) {
        var labels = {
            watch_streak: 'streak',
            prediction_made: 'prediction',
            win: 'win',
            lose: 'loss',
            points: 'points'
        };
        return labels[type] || type || 'event';
    }

    function chartForeColor() {
        var checkbox = byId('dark-mode');
        return checkbox && checkbox.checked === false ? '#373d3f' : '#f5f5f5';
    }

    function chartTooltipTheme() {
        var checkbox = byId('dark-mode');
        return checkbox && checkbox.checked === false ? 'light' : 'dark';
    }

    function applyHistoryTheme() {
        var panel = byId('history-panel');
        if (!panel) return;
        var checkbox = byId('dark-mode');
        var dark = !checkbox || checkbox.checked !== false;
        panel.classList.toggle('history-dark', dark);
        // ApexCharts captures foreColor at construction, so redraw the two
        // charts when the dashboard theme changes while History is visible.
        if (state.visible && state.lastDaily) {
            renderCharts(state.lastDaily);
        } else if (state.lastDaily) {
            state.chartThemeStale = true;
        }
    }

    function buildUrl(path, params) {
        var query = [];
        var payload = params || {};
        Object.keys(payload).forEach(function (key) {
            var value = payload[key];
            if (value !== undefined && value !== null && value !== '') {
                query.push(encodeURIComponent(key) + '=' + encodeURIComponent(value));
            }
        });
        if (shellToken) {
            query.push('shell_token=' + encodeURIComponent(shellToken));
        }
        return '/history/' + path + (query.length ? '?' + query.join('&') : '');
    }

    // A group of requests that is given up as a whole: when it is replaced,
    // when one of its requests fails, or after REQUEST_TIMEOUT_MS.
    function newRequest() {
        var request = {
            controller: typeof AbortController === 'function' ? new AbortController() : null,
            timer: null
        };
        request.cancel = function () {
            clearTimeout(request.timer);
            if (request.controller) {
                try { request.controller.abort(); } catch (error) { /* ignore */ }
            }
        };
        request.expired = new Promise(function (resolve, reject) {
            request.timer = setTimeout(function () {
                reject(new Error('History did not respond in time. Try Refresh.'));
                request.cancel();
            }, REQUEST_TIMEOUT_MS);
        });
        request.run = function (promises) {
            return Promise.race([Promise.all(promises), request.expired]);
        };
        return request;
    }

    function fetchJson(path, params, request, method) {
        return fetch(buildUrl(path, params), {
            method: method || 'GET',
            credentials: 'same-origin',
            headers: { Accept: 'application/json' },
            signal: request && request.controller ? request.controller.signal : undefined
        }).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (body) {
                if (!response.ok) {
                    throw new Error(body.error || ('HTTP ' + response.status));
                }
                return body;
            });
        });
    }

    // state.notice (what a delete did) leads every status until a refresh
    // has shown it with fresh data.
    function setStatus(message) {
        var status = byId('history-status');
        var text = [state.notice, message].filter(Boolean).join(' ');
        if (status) status.textContent = text;
    }

    function showError(message) {
        var box = byId('history-error');
        if (!box) return;
        box.textContent = message;
        box.style.display = message ? 'block' : 'none';
    }

    // -- panel / tab injection ---------------------------------------------
    function buildPanel() {
        if (byId('history-panel')) return;
        var panel = document.createElement('div');
        panel.id = 'history-panel';
        panel.style.display = 'none';
        panel.innerHTML = [
            '<div class="box history-header">',
            '  <div class="history-toolbar">',
            '    <div class="history-windows" id="history-windows"></div>',
            '    <div class="history-controls">',
            '      <label class="history-filter">Streamer',
            '        <span class="select is-small"><select id="history-streamer"></select></span>',
            '      </label>',
            '      <label class="history-filter">Sessions',
            '        <span class="select is-small"><select id="history-session-kind">',
            '          <option value="watch">watch sessions</option>',
            '          <option value="stream">live sessions</option>',
            '          <option value="run">miner runs</option>',
            '        </select></span>',
            '      </label>',
            '      <button id="history-refresh" class="button is-small" type="button">Refresh</button>',
            '    </div>',
            '  </div>',
            '  <div id="history-status" class="history-status"></div>',
            '  <p id="history-imported" class="history-imported" style="display:none"></p>',
            '  <div id="history-error" class="notification is-danger" role="alert" style="display:none"></div>',
            '</div>',
            '<div id="history-cards" class="history-cards"></div>',
            '<div class="history-grid">',
            '  <div class="box history-chart-box">',
            '    <h3 class="title is-5">Daily points</h3>',
            '    <div id="history-points-chart" class="history-chart"></div>',
            '  </div>',
            '  <div class="box history-chart-box">',
            '    <h3 class="title is-5">Watch time</h3>',
            '    <div id="history-watch-chart" class="history-chart"></div>',
            '  </div>',
            '</div>',
            '<div class="box history-panel-box">',
            '  <h3 class="title is-5">Streaming and watch activity</h3>',
            '  <div id="history-activity" class="history-activity"></div>',
            '</div>',
            '<div class="history-grid">',
            '  <div class="box history-panel-box">',
            '    <h3 class="title is-5">Games</h3>',
            '    <p id="history-games-note" class="history-imported" style="display:none"></p>',
            '    <div id="history-games" class="history-table-wrap"></div>',
            '  </div>',
            '  <div class="box history-panel-box">',
            '    <h3 class="title is-5">Drops claimed</h3>',
            '    <div id="history-drops" class="history-table-wrap"></div>',
            '  </div>',
            '</div>',
            '<div class="box history-panel-box">',
            '  <h3 class="title is-5">Streamers</h3>',
            '  <div id="history-streamers" class="history-table-wrap"></div>',
            '</div>',
            '<div class="box history-panel-box">',
            '  <h3 class="title is-5">Farming sessions</h3>',
            '  <div id="history-sessions" class="history-table-wrap"></div>',
            '</div>',
            '<div class="box history-panel-box">',
            '  <h3 class="title is-5">Recent events</h3>',
            '  <div id="history-events" class="history-events"></div>',
            '</div>',
            '<div class="box history-detail" id="history-detail" style="display:none"></div>'
        ].join('\n');

        var logsPanel = byId('logs-panel');
        if (logsPanel && logsPanel.parentNode) {
            logsPanel.parentNode.insertBefore(panel, logsPanel.nextSibling);
        } else {
            var container = document.querySelector('.container');
            if (container) container.appendChild(panel);
        }
    }

    function buildTabButton() {
        if (byId('tab-history')) return;
        var tabs = byId('dashboard-tabs');
        if (!tabs) return;
        var button = document.createElement('button');
        button.id = 'tab-history';
        button.className = 'button is-small';
        button.type = 'button';
        button.textContent = 'History';
        button.addEventListener('click', function () {
            switchDashboardTab('history');
        });
        tabs.appendChild(button);
    }

    function wrapTabSwitcher() {
        if (typeof window.switchDashboardTab !== 'function') return;
        if (window.switchDashboardTab.__historyWrapped) return;
        var baseSwitch = window.switchDashboardTab;
        var wrapped = function (tabName) {
            baseSwitch(tabName);
            var isHistory = tabName === 'history';
            var panel = byId('history-panel');
            if (panel) panel.style.display = isHistory ? 'block' : 'none';
            var button = byId('tab-history');
            if (button) {
                button.classList.toggle('is-link', isHistory);
            }
            if (isHistory) {
                showHistory();
            } else {
                hideHistory();
            }
            if (tabName === 'config') {
                if (byId('history-import-status')) importControl.show();
            } else {
                importControl.hide();
            }
        };
        wrapped.__historyWrapped = true;
        window.switchDashboardTab = wrapped;
    }

    // -- the Config tab's Import button ---------------------------------------
    var importControl = createImportControl({
        fetchStatus: function () { return abortableImportFetch('GET'); },
        postImport: function () { return abortableImportFetch('POST'); },
        render: function (view) {
            var text = byId('history-import-status');
            var button = byId('history-import-button');
            if (!text || !button) return;
            text.textContent = view.text;
            button.style.display = view.showButton ? '' : 'none';
            button.disabled = false;
        },
        setTimer: function (fn, ms) { return setTimeout(fn, ms); },
        clearTimer: function (id) { clearTimeout(id); }
    });

    function abortableImportFetch(method) {
        var request = {
            controller: typeof AbortController === 'function' ? new AbortController() : null
        };
        var promise = fetchJson('import', null, request, method);
        promise.abort = function () {
            if (request.controller) request.controller.abort();
        };
        return promise;
    }

    function startImport() {
        var button = byId('history-import-button');
        if (button) button.disabled = true;
        importControl.start();
    }

    // -- controls ----------------------------------------------------------
    function renderWindows() {
        var container = byId('history-windows');
        if (!container) return;
        container.innerHTML = '';
        DAY_OPTIONS.forEach(function (days) {
            var button = document.createElement('button');
            button.type = 'button';
            button.className = 'button is-small' + (state.days === days ? ' is-link' : '');
            button.textContent = days === 365 ? '1 year' : days + ' days';
            button.addEventListener('click', function () {
                if (state.days === days) return;
                state.days = days;
                renderWindows();
                refreshHistory(true);
            });
            container.appendChild(button);
        });
    }

    function bindControls() {
        var importButton = byId('history-import-button');
        if (importButton) importButton.addEventListener('click', startImport);
        var refresh = byId('history-refresh');
        if (refresh) {
            refresh.addEventListener('click', function () {
                refreshHistory(true);
            });
        }
        var streamer = byId('history-streamer');
        if (streamer) {
            streamer.addEventListener('change', function () {
                state.streamer = streamer.value || '';
                closeStreamerDetail();
                refreshHistory(true);
            });
        }
        var kind = byId('history-session-kind');
        if (kind) {
            kind.value = state.sessionKind;
            kind.addEventListener('change', function () {
                state.sessionKind = kind.value || 'watch';
                refreshHistory(true);
            });
        }
        var darkMode = byId('dark-mode');
        if (darkMode) {
            darkMode.addEventListener('change', applyHistoryTheme);
        }
        var games = byId('history-games');
        if (games) {
            games.addEventListener('click', function (event) {
                var clear = event.target.closest('[data-history-game-clear]');
                var link = event.target.closest('[data-history-game]');
                if (!clear && !link) return;
                event.preventDefault();
                var game = link ? link.getAttribute('data-history-game') : '';
                if (game === state.dropGame) return;
                state.dropGame = game;
                refreshHistory(true);
            });
        }
        ['history-streamers', 'history-drops', 'history-events'].forEach(function (id) {
            var list = byId(id);
            if (!list) return;
            list.addEventListener('click', function (event) {
                var scope = event.target.closest('[data-history-streamers-scope]');
                if (scope) {
                    event.preventDefault();
                    var next = scope.getAttribute('data-history-streamers-scope') === 'all'
                        ? 'all' : 'window';
                    if (next === state.streamerScope) return;
                    state.streamerScope = next;
                    refreshHistory(true);
                    return;
                }
                var link = event.target.closest('[data-history-streamer]');
                if (!link) return;
                event.preventDefault();
                loadStreamerDetail(link.getAttribute('data-history-streamer'), {
                    scroll: true
                });
            });
        });
        var detail = byId('history-detail');
        if (detail) {
            detail.addEventListener('click', function (event) {
                if (event.target.closest('[data-history-detail-close]')) {
                    closeStreamerDetail();
                    return;
                }
                var remove = event.target.closest('[data-history-delete]');
                if (remove && !remove.disabled) {
                    confirmDeleteHistory(remove.getAttribute('data-history-delete'));
                }
            });
        }
    }

    // -- show / hide / polling --------------------------------------------
    function selectionKey() {
        return [state.days, state.streamer, state.sessionKind, state.dropGame,
            state.streamerScope].join('|');
    }

    function showHistory() {
        state.visible = true;
        renderWindows();
        if (state.chartThemeStale && state.lastDaily) {
            renderCharts(state.lastDaily);
        }
        if (!state.loadedAt || state.loadedKey !== selectionKey() ||
                Date.now() - state.loadedAt > REFRESH_MS) {
            refreshHistory();
        }
        if (state.timer) clearInterval(state.timer);
        state.timer = setInterval(function () {
            if (state.visible && document.visibilityState !== 'hidden') {
                refreshHistory();
            }
        }, REFRESH_MS);
    }

    function clearRetry() {
        if (state.retryTimer) {
            clearTimeout(state.retryTimer);
            state.retryTimer = null;
        }
    }

    function hideHistory() {
        state.visible = false;
        clearRetry();
        if (state.timer) {
            clearInterval(state.timer);
            state.timer = null;
        }
        // Nothing renders into the hidden panel; showHistory() reloads.
        if (state.request) {
            state.request.cancel();
            state.request = null;
        }
    }

    // A selection change passes replace=true: the refresh in flight is for
    // the old selection, so it is cancelled.  Timed refreshes leave a
    // refresh in flight alone.
    function refreshHistory(replace) {
        if (!state.visible) return;
        if (state.request) {
            if (!replace) return;
            state.request.cancel();
        }
        clearRetry();
        var request = newRequest();
        state.request = request;
        var selection = {
            days: state.days,
            streamer: state.streamer,
            kind: state.sessionKind,
            game: state.dropGame,
            scope: state.streamerScope,
            key: selectionKey()
        };
        showError('');
        setStatus('Loading history…');
        if (state.detailStreamer) {
            // A selection change or Refresh reloads the open drill-down
            // now; a timed refresh updates it in place.
            loadStreamerDetail(state.detailStreamer, { background: !replace });
        }

        var params = { days: selection.days };
        var filtered = { days: selection.days, streamer: selection.streamer };
        // The Streamers box's list of every streamer: null for the window's
        // list, else { payload } (with fetchedAt when read now) or { error }.
        // Its failure is shown in the box alone, but a cancelled batch still
        // fails as a whole below.
        var allStreamers = Promise.resolve(null);
        if (selection.scope === 'all') {
            var cached = state.allStreamers;
            allStreamers = allStreamersFetchNeeded(selection.scope, cached, replace, Date.now())
                ? fetchJson('streamers/all', null, request).then(function (payload) {
                    return { payload: payload, fetchedAt: Date.now() };
                }, function (error) {
                    if (request.controller && request.controller.signal.aborted) {
                        throw error;
                    }
                    return { error: error && error.message ? error.message : String(error) };
                })
                : Promise.resolve({ payload: cached.payload });
        }
        request.run([
            fetchJson('overview', params, request),
            fetchJson('streamers', params, request),
            fetchJson('daily', filtered, request),
            fetchJson('sessions', {
                kind: selection.kind,
                days: selection.days,
                streamer: selection.streamer,
                limit: 100
            }, request),
            fetchJson('events', {
                days: selection.days,
                streamer: selection.streamer,
                limit: 100
            }, request),
            fetchJson('activity', filtered, request),
            fetchJson('games', filtered, request),
            fetchJson('drops', {
                days: selection.days,
                streamer: selection.streamer,
                game: selection.game,
                limit: 100
            }, request),
            allStreamers
        ]).then(function (results) {
            if (state.request !== request) return;
            if (results[8] && results[8].fetchedAt) {
                state.allStreamers = {
                    payload: results[8].payload,
                    fetchedAt: results[8].fetchedAt
                };
            } else if (results[8] && results[8].error) {
                // Not kept, so the next refresh asks again.
                state.allStreamers = null;
            }
            renderImportNote(results[0]);
            renderCards(results[0]);
            renderStreamerOptions(results[1], selection.streamer);
            renderStreamers(results[1], selection.streamer, results[8]);
            state.lastDaily = results[2];
            renderCharts(results[2]);
            renderSessions(results[3], selection.kind);
            renderEvents(results[4]);
            renderActivity(results[5]);
            renderGames(results[6], selection.game);
            renderDrops(results[7], selection.game);
            state.loadedAt = Date.now();
            state.loadedKey = selection.key;
            setStatus('Updated ' + new Date().toLocaleTimeString());
            state.notice = '';
        }).catch(function (error) {
            if (state.request !== request) return;
            var message = error && error.message ? error.message : String(error);
            if (/not available/i.test(message)) {
                setStatus('History recorder is starting…');
                showError('');
                clearRetry();
                state.retryTimer = setTimeout(function () {
                    state.retryTimer = null;
                    if (state.visible) refreshHistory();
                }, 5000);
            } else {
                showError(message);
                setStatus('');
            }
        }).finally(function () {
            // Stops the other requests of a batch that failed.
            request.cancel();
            if (state.request === request) state.request = null;
        });
    }

    // -- rendering ---------------------------------------------------------
    function renderImportNote(overview) {
        var note = byId('history-imported');
        if (!note) return;
        var text = importNoteText(overview, function (timestamp) {
            return new Date(timestamp * 1000).toLocaleDateString();
        });
        note.textContent = text;
        note.style.display = text ? '' : 'none';
    }

    function renderCards(overview) {
        var container = byId('history-cards');
        if (!container) return;
        var windowStats = overview.window || {};
        var today = overview.today || {};
        var lifetime = overview.lifetime || {};
        var run = overview.current_run;
        var cards = [
            {
                label: 'Points gained',
                value: formatSigned(windowStats.points_gained),
                meta: 'Today ' + formatSigned(today.points_gained) +
                    ' · All-time ' + formatSigned(lifetime.points_gained)
            },
            {
                label: 'Points spent',
                value: formatNumber(windowStats.points_spent),
                meta: 'Predictions, rewards and redemptions'
            },
            {
                label: 'Watch time',
                value: formatDuration(windowStats.watch_seconds),
                meta: 'Today ' + formatDuration(today.watch_seconds) +
                    ' · All-time ' + formatDuration(lifetime.watch_seconds)
            },
            {
                label: 'Streak hits',
                value: formatNumber(windowStats.streak_count),
                meta: 'Today ' + formatNumber(today.streak_count)
            },
            {
                label: 'Drops claimed',
                value: formatNumber(windowStats.drops),
                meta: 'Today ' + formatNumber(today.drops) +
                    ' · All-time ' + formatNumber(lifetime.drops)
            },
            {
                label: 'Active now',
                value: formatNumber(overview.active_watch_sessions),
                meta: overview.live_streams + ' live · ' +
                    (run ? 'run ' + formatDuration(serverNow(overview) - run.started_at) : 'no run')
            }
        ];
        container.innerHTML = cards.map(function (card) {
            return '<div class="history-card">' +
                '<p class="history-card-label">' + escapeHtml(card.label) + '</p>' +
                '<p class="history-card-value">' + escapeHtml(card.value) + '</p>' +
                '<p class="history-card-meta">' + escapeHtml(card.meta) + '</p>' +
                '</div>';
        }).join('');
    }

    function renderStreamerOptions(streamersPayload, current) {
        var select = byId('history-streamer');
        if (!select) return;
        var names = (streamersPayload.streamers || []).map(function (item) {
            return item.streamer;
        });
        // Keep a selected streamer with no activity in this window, so the
        // filter shown is the one the data was loaded with.
        if (current && names.indexOf(current) === -1) {
            names.push(current);
        }
        names.sort();
        var options = ['<option value="">All streamers</option>'];
        names.forEach(function (name) {
            options.push('<option value="' + escapeHtml(name) + '">' +
                escapeHtml(name) + '</option>');
        });
        select.innerHTML = options.join('');
        select.value = current || '';
    }

    function destroyChart(name) {
        if (state.charts[name]) {
            try { state.charts[name].destroy(); } catch (error) { /* ignore */ }
            state.charts[name] = null;
        }
    }

    function renderCharts(dailyPayload) {
        var rows = (dailyPayload && dailyPayload.daily) || [];
        if (typeof ApexCharts === 'undefined') return;
        var categories = rows.map(function (row) { return row.day; });
        var gains = rows.map(function (row) { return Number(row.points_gained) || 0; });
        var spent = rows.map(function (row) { return -(Number(row.points_spent) || 0); });
        var watchHours = rows.map(function (row) {
            return Number(((Number(row.watch_seconds) || 0) / 3600).toFixed(2));
        });
        var foreColor = chartForeColor();

        destroyChart('points');
        var pointsEl = byId('history-points-chart');
        if (pointsEl) {
            state.charts.points = new ApexCharts(pointsEl, {
                chart: {
                    type: 'bar',
                    height: 260,
                    toolbar: { show: false },
                    foreColor: foreColor
                },
                series: [
                    { name: 'Gained', data: gains },
                    { name: 'Spent / lost', data: spent }
                ],
                colors: ['#3b82f6', '#ef4444'],
                plotOptions: { bar: { columnWidth: '65%' } },
                dataLabels: { enabled: false },
                xaxis: { categories: categories, labels: { rotate: -45 } },
                legend: { position: 'top' },
                tooltip: {
                    theme: chartTooltipTheme(),
                    y: { formatter: function (value) { return formatNumber(value); } }
                },
                noData: { text: 'No points recorded in this window.' }
            });
            state.charts.points.render();
        }

        destroyChart('watch');
        var watchEl = byId('history-watch-chart');
        if (watchEl) {
            state.charts.watch = new ApexCharts(watchEl, {
                chart: {
                    type: 'area',
                    height: 260,
                    toolbar: { show: false },
                    foreColor: foreColor
                },
                series: [{ name: 'Watched', data: watchHours }],
                colors: ['#10b981'],
                dataLabels: { enabled: false },
                stroke: { curve: 'smooth', width: 2 },
                fill: { opacity: 0.25 },
                xaxis: { categories: categories, labels: { rotate: -45 } },
                yaxis: { labels: { formatter: function (value) { return formatHours(value); } } },
                tooltip: {
                    theme: chartTooltipTheme(),
                    y: {
                        formatter: function (value, opts) {
                            var index = opts && typeof opts.dataPointIndex === 'number'
                                ? opts.dataPointIndex
                                : -1;
                            var row = rows[index];
                            if (row) return formatDuration(row.watch_seconds);
                            return formatDuration(value * 3600);
                        }
                    }
                },
                noData: { text: 'No watch time recorded in this window.' }
            });
            state.charts.watch.render();
        }
    }

    function renderActivity(activityPayload) {
        var container = byId('history-activity');
        if (!container) return;
        var days = (activityPayload && activityPayload.day_list) || [];
        var streamers = (activityPayload && activityPayload.streamers) || [];
        if (!days.length || !streamers.length) {
            container.innerHTML = '<p class="history-empty">No activity recorded yet.</p>';
            return;
        }
        var maxWatch = 1;
        var maxLive = 1;
        streamers.forEach(function (item) {
            Object.keys(item.days || {}).forEach(function (day) {
                var cell = item.days[day];
                maxWatch = Math.max(maxWatch, Number(cell.watch_seconds) || 0);
                maxLive = Math.max(maxLive, Number(cell.live_seconds) || 0);
            });
        });

        var header = ['<th class="history-heatmap-streamer">Streamer</th>'];
        days.forEach(function (day) {
            header.push('<th title="' + escapeHtml(day) + '">' +
                escapeHtml(formatDay(day)) + '</th>');
        });

        var body = streamers.map(function (item) {
            var cells = ['<td class="history-heatmap-streamer">' +
                escapeHtml(item.streamer) + '</td>'];
            days.forEach(function (day) {
                var cell = (item.days || {})[day] || {};
                var watch = Number(cell.watch_seconds) || 0;
                var live = Number(cell.live_seconds) || 0;
                var strength = watch > 0
                    ? 0.12 + (0.78 * Math.min(1, watch / maxWatch))
                    : (live > 0 ? 0.06 + (0.35 * Math.min(1, live / maxLive)) : 0);
                var text = watch > 0
                    ? (watch >= 3600
                        ? (watch / 3600).toFixed(1) + 'h'
                        : Math.max(1, Math.round(watch / 60)) + 'm')
                    : (live > 0 ? '•' : '');
                var title = day + '\nWatched: ' + formatDuration(watch) +
                    '\nLive: ' + formatDuration(live) +
                    '\nPoints: ' + formatSigned(cell.points_gained || 0) +
                    '\nStreaks: ' + formatNumber(cell.streak_count || 0);
                cells.push(
                    '<td class="history-heatmap-cell" title="' + escapeHtml(title) + '"' +
                    ' style="background:rgba(59,130,246,' + strength.toFixed(3) + ')">' +
                    escapeHtml(text) + '</td>'
                );
            });
            return '<tr>' + cells.join('') + '</tr>';
        });

        container.innerHTML = '<div class="history-heatmap-scroll"><table class="history-heatmap">' +
            '<thead><tr>' + header.join('') + '</tr></thead>' +
            '<tbody>' + body.join('') + '</tbody></table></div>';
    }

    // allResult is what the refresh got for the list of every streamer
    // (see allStreamersBoxHtml) when the box lists every streamer,
    // otherwise null.
    function renderStreamers(streamersPayload, selected, allResult) {
        var container = byId('history-streamers');
        if (!container) return;
        if (allResult) {
            container.innerHTML = allStreamersBoxHtml(allResult, formatTime, selected);
            return;
        }
        var scopeLine = streamersScopeLine('window');
        var items = (streamersPayload.streamers || []).slice();
        if (selected) {
            items = items.filter(function (item) {
                return item.streamer === selected;
            });
        }
        if (!items.length) {
            container.innerHTML = scopeLine +
                '<p class="history-empty">No streamer history in this window.</p>';
            return;
        }
        var rows = items.map(function (item) {
            var badges = [];
            if (item.live_stream) {
                badges.push('<span class="tag is-success is-light">live</span>');
            }
            if (item.active_watch) {
                badges.push('<span class="tag is-info is-light">watching: ' +
                    escapeHtml(reasonLabel(item.active_watch.reason)) + '</span>');
            }
            if (item.live_streak_at) {
                badges.push('<span class="tag is-warning is-light" title="Streak claimed this stream: ' +
                    escapeHtml(formatTime(item.live_streak_at)) + '">streak</span>');
            }
            return '<tr>' +
                '<td>' + streamerLink(item.streamer) + ' ' + badges.join(' ') + '</td>' +
                '<td class="num">' + escapeHtml(formatSigned(item.points_gained)) + '</td>' +
                '<td class="num">' + escapeHtml(formatNumber(item.points_spent)) + '</td>' +
                '<td class="num">' + escapeHtml(formatDuration(item.watch_seconds)) + '</td>' +
                '<td class="num">' + escapeHtml(formatNumber(item.watch_sessions)) + '</td>' +
                '<td class="num">' + escapeHtml(formatNumber(item.stream_sessions)) + '</td>' +
                '<td class="num">' + escapeHtml(formatNumber(item.streak_count)) + '</td>' +
                '<td class="history-muted">' + escapeHtml(formatTime(item.last_seen)) + '</td>' +
                '</tr>';
        }).join('');
        container.innerHTML = scopeLine +
            '<table class="table is-fullwidth is-narrow is-hoverable history-table">' +
            '<thead><tr><th>Streamer</th><th class="num">Gained</th>' +
            '<th class="num">Spent</th><th class="num">Watch</th>' +
            '<th class="num">Sessions</th><th class="num">Live</th>' +
            '<th class="num">Streaks</th><th>Last seen</th></tr></thead>' +
            '<tbody>' + rows + '</tbody></table>';
    }

    function gameRows(items, linked) {
        return items.map(function (item) {
            var label = escapeHtml(gameLabel(item));
            var name = linked && item.game && item.drops > 0
                ? '<a href="#" data-history-game="' + escapeHtml(item.game) + '">' + label + '</a>'
                : label;
            return '<tr><td>' + name + '</td>' +
                '<td class="num">' + escapeHtml(formatDuration(item.watch_seconds)) + '</td>' +
                '<td class="num">' + escapeHtml(formatSigned(item.points_gained)) + '</td>' +
                '<td class="num">' + escapeHtml(formatNumber(item.drops)) + '</td>' +
                (linked ? '<td class="num">' + escapeHtml(formatNumber(item.streamers)) + '</td>' : '') +
                '</tr>';
        }).join('');
    }

    function gamesTable(items, linked) {
        return '<table class="table is-fullwidth is-narrow is-hoverable history-table">' +
            '<thead><tr><th>Game</th><th class="num">Watch</th><th class="num">Gained</th>' +
            '<th class="num">Drops</th>' + (linked ? '<th class="num">Streamers</th>' : '') +
            '</tr></thead><tbody>' + gameRows(items, linked) + '</tbody></table>';
    }

    function renderGames(gamesPayload, selectedGame) {
        var container = byId('history-games');
        if (!container) return;
        var note = byId('history-games-note');
        if (note) {
            var text = gamesNoteText(gamesPayload, function (timestamp) {
                return new Date(timestamp * 1000).toLocaleDateString();
            });
            note.textContent = text;
            note.style.display = text ? '' : 'none';
        }
        var items = (gamesPayload && gamesPayload.games) || [];
        // Shown even with no games, so a filter carried over from another
        // window or streamer can always be cleared.
        var filter = selectedGame
            ? '<p class="history-summary-line">Drops list: ' + escapeHtml(selectedGame) +
                ' · <a href="#" data-history-game-clear>show every game</a></p>'
            : '';
        if (!items.length) {
            container.innerHTML = filter +
                '<p class="history-empty">No games recorded in this window.</p>';
            return;
        }
        container.innerHTML = (filter ||
            '<p class="history-summary-line">Select a game to list only its drops.</p>') +
            gamesTable(items, true);
    }

    function dropRows(items, showChannel) {
        return items.map(function (drop) {
            var game = drop.game || (drop.quest ? 'Quest' : '—');
            return '<tr><td class="history-muted">' + escapeHtml(formatTime(drop.ts)) + '</td>' +
                '<td>' + escapeHtml(dropItemText(drop)) +
                (drop.quest ? ' <span class="tag is-info is-light">quest</span>' : '') + '</td>' +
                '<td>' + escapeHtml(game) + '</td>' +
                '<td>' + escapeHtml(drop.campaign || '—') + '</td>' +
                (showChannel
                    ? '<td>' + (drop.streamer
                        // Also a channel History has no other records of
                        // (one the miner found only for Drops): its
                        // drill-down shows its drops and can delete them.
                        ? '<a href="#" data-history-streamer="' + escapeHtml(drop.streamer) + '">' +
                            escapeHtml(drop.streamer) + '</a>'
                        : '—') + '</td>'
                    : '') +
                '</tr>';
        }).join('');
    }

    function dropsTable(items, showChannel) {
        return '<table class="table is-fullwidth is-narrow history-table">' +
            '<thead><tr><th>Claimed</th><th>Reward</th><th>Game</th><th>Campaign</th>' +
            (showChannel ? '<th>Channel</th>' : '') + '</tr></thead>' +
            '<tbody>' + dropRows(items, showChannel) + '</tbody></table>';
    }

    function renderDrops(dropsPayload, selectedGame) {
        var container = byId('history-drops');
        if (!container) return;
        var items = (dropsPayload && dropsPayload.drops) || [];
        if (!items.length) {
            container.innerHTML = '<p class="history-empty">' + (selectedGame
                ? 'No ' + escapeHtml(selectedGame) + ' drops claimed in this window.'
                : 'No drops claimed in this window.') + '</p>';
            return;
        }
        container.innerHTML = '<p class="history-summary-line">Showing ' + items.length +
            ' of ' + formatNumber(dropsPayload.total) + ' in this window.</p>' +
            dropsTable(items, true);
    }

    function renderSessions(sessionsPayload, selectedKind) {
        var container = byId('history-sessions');
        if (!container) return;
        var items = (sessionsPayload && sessionsPayload.sessions) || [];
        var kind = (sessionsPayload && sessionsPayload.kind) || selectedKind;
        if (!items.length) {
            container.innerHTML = '<p class="history-empty">No sessions recorded in this window.</p>';
            return;
        }
        var rows = items.map(function (item) {
            var name = kind === 'run' ? 'miner run' : (item.streamer || '');
            var info = kind === 'watch'
                ? reasonLabel(item.reason)
                : (kind === 'stream'
                    ? [item.game, item.title].filter(Boolean).join(' · ') || '—'
                    : item.version || '—');
            return '<tr' + (item.active ? ' class="history-active-row"' : '') + '>' +
                '<td>' + escapeHtml(name) + '</td>' +
                '<td>' + escapeHtml(info) + '</td>' +
                '<td class="history-muted">' + escapeHtml(formatTime(item.started_at)) + '</td>' +
                '<td class="num">' + escapeHtml(formatDuration(item.duration_seconds)) + '</td>' +
                '<td>' + (item.active
                    ? '<span class="tag is-success is-light">active</span>'
                    : '<span class="history-muted">' + escapeHtml(formatTime(item.ended_at)) + '</span>') +
                '</td></tr>';
        }).join('');
        container.innerHTML = '<p class="history-summary-line">Showing ' + items.length +
            ' of ' + formatNumber(sessionsPayload.total) + ' in this window.</p>' +
            '<table class="table is-fullwidth is-narrow history-table">' +
            '<thead><tr><th>' + (kind === 'run' ? 'Run' : 'Streamer') + '</th>' +
            '<th>' + (kind === 'watch' ? 'Reason' : (kind === 'stream' ? 'Stream' : 'Version')) + '</th>' +
            '<th>Started</th><th class="num">Duration</th><th>Status</th></tr></thead>' +
            '<tbody>' + rows + '</tbody></table>';
    }

    function renderEvents(eventsPayload) {
        var container = byId('history-events');
        if (!container) return;
        container.innerHTML = eventsHtml((eventsPayload && eventsPayload.events) || [], formatTime);
    }

    function closeStreamerDetail() {
        if (state.detailRequest) {
            state.detailRequest.cancel();
            state.detailRequest = null;
        }
        state.detailStreamer = '';
        state.detailMessage = null;
        var container = byId('history-detail');
        if (container) container.style.display = 'none';
    }

    // A streamer name as the server matches it (clean_streamer): without
    // surrounding spaces, in any case.  The server reports every name this
    // way, but a name typed in or kept from an older page may not be.
    function cleanStreamer(name) {
        return String(name || '').trim().toLowerCase();
    }

    function sameStreamer(a, b) {
        return cleanStreamer(a) === cleanStreamer(b);
    }

    function detailHead(streamer) {
        var message = detailMessageFor(state, streamer);
        var button = deleteButtonState(state, streamer);
        return '<div class="history-detail-top">' +
            '<div class="history-detail-head">' +
            '<h3 class="title is-4">' + escapeHtml(streamer) + '</h3>' +
            '<div class="buttons">' +
            '<button class="button is-small is-danger is-outlined' + (button.loading ? ' is-loading' : '') +
                '" type="button" data-history-delete="' + escapeHtml(streamer) + '"' +
                (button.disabled ? ' disabled' : '') + '>Delete history</button>' +
            '<button class="button is-small" type="button" data-history-detail-close>Close</button>' +
            '</div></div>' +
            (message
                ? '<div class="notification is-danger is-light history-detail-message" role="alert">' +
                    escapeHtml(message) + '</div>'
                : '') +
            '</div>';
    }

    // Redraws the drill-down's header (its buttons and message) without
    // touching the data below it.
    function renderDetailHead() {
        var container = byId('history-detail');
        if (!container || !state.detailStreamer) return;
        var top = container.querySelector('.history-detail-top');
        if (top) top.outerHTML = detailHead(state.detailStreamer);
    }

    // What the panels show includes History that is gone: clear them until a
    // refresh replaces them, so a reload that fails never leaves the deleted
    // numbers on screen.
    function clearPanels() {
        destroyChart('points');
        destroyChart('watch');
        state.lastDaily = null;
        ['history-cards', 'history-points-chart', 'history-watch-chart', 'history-activity',
            'history-games', 'history-drops', 'history-streamers', 'history-sessions',
            'history-events'].forEach(function (id) {
            var element = byId(id);
            if (element) element.innerHTML = '<p class="history-empty">Reloading…</p>';
        });
    }

    // -- deleting a streamer's History -----------------------------------------
    function confirmDeleteHistory(streamer) {
        if (!streamer || state.deleting) return;
        var message = 'This deletes everything History recorded for ' + streamer +
            ': points, spends, predictions, watch and live sessions, watch streaks, the drops ' +
            'Twitch credited to their channel, their game totals, and the ' +
            'daily and all-time totals. Their analytics data and the Points tab are not changed. ' +
            'If ' + streamer + ' is still in your miner configuration, activity after the ' +
            'delete is recorded again.';
        var onConfirm = function () { deleteHistory(streamer); };
        if (typeof window.showConfirmDialog === 'function' && byId('confirm-modal')) {
            window.showConfirmDialog({
                title: 'Delete History for ' + streamer + '?',
                message: message,
                confirmLabel: 'Delete history',
                onConfirm: onConfirm
            });
        } else if (window.confirm(message)) {
            onConfirm();
        }
    }

    // -- the delete flow --------------------------------------------------------
    // These functions read and change only the state object `s` they are
    // given (the tab's state) and reach the page only through `ui`, so the
    // tests drive them without a browser.

    // The drill-down's message for streamer, if it has one.
    function detailMessageFor(s, streamer) {
        return s.detailMessage && sameStreamer(s.detailMessage.streamer, streamer)
            ? s.detailMessage.text : '';
    }

    // One delete runs at a time: every Delete history button is disabled
    // while one does, and the deleting streamer's shows it is busy.
    function deleteButtonState(s, streamer) {
        return {
            disabled: !!s.deleting,
            loading: !!(s.deleting && sameStreamer(s.deleting.streamer, streamer))
        };
    }

    // Says why a delete failed: in the drill-down when it shows that
    // streamer, otherwise in the status line.
    function reportDeleteProblem(s, ui, streamer, text) {
        if (s.detailStreamer && sameStreamer(s.detailStreamer, streamer)) {
            s.detailMessage = { streamer: streamer, text: text };
            ui.renderHead();
        } else {
            s.notice = text;
            ui.status();
        }
    }

    // Deletes streamer's History.  `ui` holds what the flow does outside
    // `s`:
    //   send(streamer)     sends the DELETE; a Promise of the answer's body
    //   renderHead()       redraws the drill-down's buttons and message
    //   status()           redraws the status line (s.notice leads it)
    //   reload()           reloads every panel
    //   forget(streamer)   drops what the tab shows of streamer and reloads
    //   setTimeout(fn, ms) / clearTimeout(id)
    // Returns the operation started, or null when one is already running.
    function runDelete(s, streamer, ui) {
        if (!streamer || s.deleting) return null;
        var operation = { streamer: streamer };
        s.deleting = operation;
        s.lastDelete = operation;
        s.detailMessage = null;
        ui.renderHead();
        // The DELETE itself is not given up: the miner may still be
        // finishing it, and whenever it answers the tab follows.  After
        // REQUEST_TIMEOUT_MS the tab stops waiting for it, though: it says
        // the outcome is not known yet, reloads, and lets the user delete
        // again (deleting twice is harmless).
        var slow = ui.setTimeout(function () {
            if (s.deleting !== operation) return;
            s.deleting = null;
            reportDeleteProblem(s, ui, streamer, 'History has not answered yet. The delete of ' +
                streamer + "'s History may still finish; the tab shows what is there now " +
                'and updates if it does. You can delete again.');
            ui.reload();
            ui.renderHead();
        }, REQUEST_TIMEOUT_MS);
        Promise.resolve().then(function () {
            return ui.send(streamer);
        }).then(function (body) {
            if (s.deleting === operation) s.deleting = null;
            if (s.lastDelete !== operation) {
                // A newer delete was started since (after this one stopped
                // being waited for): the History is gone all the same, but
                // what the newer delete reported stays, in the status line
                // once the drill-down closes.
                var newer = detailMessageFor(s, streamer);
                ui.forget(streamer);
                if (newer) {
                    s.notice = newer;
                    ui.status();
                }
                ui.renderHead();
                return;
            }
            var deleted = (body && body.deleted) || {};
            var rows = Object.keys(deleted).reduce(function (sum, table) {
                return sum + (Number(deleted[table]) || 0);
            }, 0);
            s.notice = rows
                ? 'Deleted the History for ' + streamer + '.'
                : 'There was no History for ' + streamer + ' to delete.';
            ui.status();
            ui.forget(streamer);
            // Another drill-down open now may offer its delete again.
            ui.renderHead();
        }).catch(function (error) {
            if (s.deleting === operation) s.deleting = null;
            if (s.lastDelete === operation) {
                var text = error && error.message ? error.message : String(error);
                s.detailMessage = null;
                reportDeleteProblem(s, ui, streamer,
                    'Could not delete the History for ' + streamer + '. ' + text);
            }
            ui.renderHead();
        }).finally(function () {
            ui.clearTimeout(slow);
        });
        return operation;
    }

    var pageDeleteUi = {
        send: function (streamer) {
            return fetchJson('streamer/' + encodeURIComponent(streamer), null, null, 'DELETE');
        },
        renderHead: function () { renderDetailHead(); },
        status: function () { setStatus(''); },
        reload: function () {
            markHistoryStale(state);
            refreshHistory(true);
        },
        forget: function (streamer) { forgetStreamers([streamer]); },
        setTimeout: function (fn, ms) { return setTimeout(fn, ms); },
        clearTimeout: function (id) { clearTimeout(id); }
    };

    function deleteHistory(streamer) {
        runDelete(state, streamer, pageDeleteUi);
    }

    // These streamers' History is gone (deleted here, or with their
    // analytics data on the Points tab): drop what the tab shows of them.
    function forgetStreamers(names) {
        var gone = names.map(function (name) {
            return cleanStreamer(String(name).replace(/\.json$/i, ''));
        });
        // While the tab is hidden, the refresh showHistory() starts is not a
        // replace one, so the list of every streamer must go too.
        markHistoryStale(state);
        if (state.detailStreamer && gone.indexOf(cleanStreamer(state.detailStreamer)) !== -1) {
            closeStreamerDetail();
        }
        var select = byId('history-streamer');
        if (state.streamer && gone.indexOf(cleanStreamer(state.streamer)) !== -1) {
            // The filter would only show an empty History now.
            state.streamer = '';
            if (select) select.value = '';
        }
        if (select) {
            Array.prototype.slice.call(select.options).forEach(function (option) {
                if (option.value && gone.indexOf(cleanStreamer(option.value)) !== -1) {
                    select.removeChild(option);
                }
            });
        }
        clearPanels();
        if (state.visible) {
            refreshHistory(true);
        } else if (state.request) {
            state.request.cancel();
            state.request = null;
        }
    }

    // options.scroll brings the drill-down into view once loaded;
    // options.background keeps what is shown until the new data arrives and
    // leaves a load already in flight alone.
    function loadStreamerDetail(streamer, options) {
        options = options || {};
        var container = byId('history-detail');
        if (!container) return;
        if (state.detailRequest) {
            if (options.background) return;
            state.detailRequest.cancel();
        }
        if (!sameStreamer(streamer, state.detailStreamer)) state.detailMessage = null;
        var request = newRequest();
        state.detailRequest = request;
        state.detailStreamer = streamer;
        var days = state.days;
        container.style.display = 'block';
        if (!options.background) {
            container.innerHTML = detailHead(streamer) +
                '<p class="history-empty">Loading ' + escapeHtml(streamer) + '…</p>';
        }
        var scroll = options.scroll;
        // The detail carries its own Streak history (streaks): the newest
        // 20 awards under every stored spelling of the name, which
        // GET /history/events, matching one stored name, would miss.
        request.run([
            fetchJson('streamer/' + encodeURIComponent(streamer), { days: days }, request)
        ]).then(function (results) {
            if (state.detailRequest !== request) return;
            renderStreamerDetail(results[0]);
            if (scroll) container.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }).catch(function (error) {
            if (state.detailRequest !== request) return;
            container.innerHTML = detailHead(streamer) +
                '<div class="notification is-danger">' +
                escapeHtml(error.message || String(error)) + '</div>';
        }).finally(function () {
            request.cancel();
            if (state.detailRequest === request) state.detailRequest = null;
        });
    }

    function sessionEndCell(session, activeLabel) {
        if (session.active) {
            return '<span class="tag is-success is-light">' + activeLabel + '</span>';
        }
        if (session.ended_at !== null && session.ended_at !== undefined) {
            return '<span class="history-muted">' + escapeHtml(formatTime(session.ended_at)) + '</span>';
        }
        // Never closed, but no longer active (for example after a crash).
        return '<span class="history-muted">last seen ' +
            escapeHtml(formatTime(session.last_seen_at)) + '</span>';
    }

    function renderStreamerDetail(detail) {
        var container = byId('history-detail');
        if (!container) return;
        var summary = detail.summary || {};
        var lifetime = summary.lifetime || {};
        var daily = detail.daily || [];
        var totalGained = daily.reduce(function (sum, row) {
            return sum + (Number(row.points_gained) || 0);
        }, 0);
        var totalWatch = daily.reduce(function (sum, row) {
            return sum + (Number(row.watch_seconds) || 0);
        }, 0);
        var totalStreaks = daily.reduce(function (sum, row) {
            return sum + (Number(row.streak_count) || 0);
        }, 0);

        var sessionRows = (detail.watch_sessions || []).slice(0, 25).map(function (session) {
            return '<tr><td>' + escapeHtml(reasonLabel(session.reason)) + '</td>' +
                '<td class="history-muted">' + escapeHtml(formatTime(session.started_at)) + '</td>' +
                '<td class="num">' + escapeHtml(formatDuration(session.watch_seconds)) + '</td>' +
                '<td>' + sessionEndCell(session, 'active') + '</td></tr>';
        }).join('');

        var streamRows = (detail.streams || []).slice(0, 15).map(function (session) {
            return '<tr><td class="history-muted">' + escapeHtml(formatTime(session.started_at)) + '</td>' +
                '<td class="num">' + escapeHtml(formatDuration(session.duration_seconds)) + '</td>' +
                '<td>' + sessionEndCell(session, 'live') + '</td><td>' + escapeHtml([session.game, session.title].filter(Boolean).join(' · ') || '—') +
                '</td></tr>';
        }).join('');

        var streakRows = (detail.streaks || []).map(function (event) {
            return '<tr><td class="history-muted">' + escapeHtml(formatTime(event.ts)) + '</td>' +
                '<td>' + escapeHtml(event.label || 'Watch streak') + '</td></tr>';
        }).join('');

        container.innerHTML = [
            detailHead(detail.streamer),
            '<div class="history-cards">',
            '  <div class="history-card"><p class="history-card-label">Window gained</p><p class="history-card-value">' +
                escapeHtml(formatSigned(totalGained)) + '</p><p class="history-card-meta">All-time ' +
                escapeHtml(formatKnown(lifetime.points_gained, formatSigned)) + '</p></div>',
            '  <div class="history-card"><p class="history-card-label">Window watch time</p><p class="history-card-value">' +
                escapeHtml(formatDuration(totalWatch)) + '</p><p class="history-card-meta">All-time ' +
                escapeHtml(formatKnown(lifetime.watch_seconds, formatDuration)) + '</p></div>',
            '  <div class="history-card"><p class="history-card-label">Window streaks</p><p class="history-card-value">' +
                escapeHtml(formatNumber(totalStreaks)) + '</p><p class="history-card-meta">Last ' +
                escapeHtml(formatTime(summary.last_streak_at)) + '</p></div>',
            '  <div class="history-card"><p class="history-card-label">Sessions</p><p class="history-card-value">' +
                escapeHtml(formatNumber(summary.watch_sessions)) + '</p><p class="history-card-meta">' +
                escapeHtml(formatNumber(summary.stream_sessions)) + ' live sessions</p></div>',
            '</div>',
            '<div class="history-detail-grid">',
            '  <div><h4 class="title is-6">Recent watch sessions</h4>' +
                (sessionRows
                    ? '<div class="history-table-wrap history-detail-table"><table class="table is-fullwidth is-narrow history-table"><thead><tr><th>Reason</th><th>Started</th><th class="num">Watched</th><th>Ended</th></tr></thead><tbody>' +
                        sessionRows + '</tbody></table></div>'
                    : '<p class="history-empty">No watch sessions.</p>') + '</div>',
            '  <div><h4 class="title is-6">Recent live sessions</h4>' +
                (streamRows
                    ? '<div class="history-table-wrap history-detail-table"><table class="table is-fullwidth is-narrow history-table"><thead><tr><th>Started</th><th class="num">Duration</th><th>Status</th><th>Stream</th></tr></thead><tbody>' +
                        streamRows + '</tbody></table></div>'
                    : '<p class="history-empty">No live sessions.</p>') + '</div>',
            '</div>',
            '<div class="history-detail-grid">',
            '  <div><h4 class="title is-6">Games</h4>' +
                ((detail.games || []).length
                    ? '<div class="history-table-wrap history-detail-table">' +
                        gamesTable(detail.games, false) + '</div>'
                    : '<p class="history-empty">No games recorded in this window.</p>') + '</div>',
            '  <div><h4 class="title is-6">Drops claimed on this channel</h4>' +
                ((detail.drops || []).length
                    ? '<div class="history-table-wrap history-detail-table">' +
                        dropsTable(detail.drops.slice(0, 25), false) + '</div>'
                    : '<p class="history-empty">No drops credited to this channel in this window.</p>') +
                '</div>',
            '</div>',
            '<h4 class="title is-6">Streak history</h4>',
            streakRows
                ? '<div class="history-table-wrap history-detail-table"><table class="table is-fullwidth is-narrow history-table"><tbody>' +
                    streakRows + '</tbody></table></div>'
                : '<p class="history-empty">No streak events yet.</p>'
        ].join('\n');
    }

    // -- install -----------------------------------------------------------
    buildPanel();
    buildTabButton();
    wrapTabSwitcher();

    // Only tests set window.__historyTestHooks: tests/js/history-refresh.test.js
    // loads this file into a fake page and drives the refresh flow with these.
    if (window.__historyTestHooks && typeof window.__historyTestHooks === 'object') {
        window.__historyTestHooks.state = state;
        window.__historyTestHooks.refreshHistory = refreshHistory;
        window.__historyTestHooks.showHistory = showHistory;
        window.__historyTestHooks.hideHistory = hideHistory;
    }

    // A Config tab change may add a streamer to import; the miner loads it
    // within seconds (script.js dispatches this after a save).
    window.addEventListener('web-config-updated', function () {
        importControl.later(IMPORT_POLL_MS * 2);
    });

    // Deleting a streamer's analytics on the Points tab also deletes their
    // History (script.js dispatches this after a successful delete).
    window.addEventListener('analytics-streamers-deleted', function (event) {
        forgetStreamers((event.detail && event.detail.streamers) || []);
    });

    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible' && state.visible) {
            refreshHistory();
        }
    });

    if (typeof window.jQuery !== 'undefined') {
        window.jQuery(document).ready(function () {
            bindControls();
            renderWindows();
            applyHistoryTheme();
            var configPanel = byId('config-panel');
            if (configPanel && configPanel.style.display !== 'none' &&
                    byId('history-import-status')) {
                // Opened on the Config tab, before the switcher was wrapped.
                importControl.show();
            }
            try {
                if (window.location.hash === '#history') {
                    switchDashboardTab('history');
                } else if (window.safeStorage &&
                           window.safeStorage.getItem('dashboardTab') === 'history') {
                    switchDashboardTab('history');
                }
            } catch (error) {
                showError('Unable to open the History tab: ' + error.message);
            }
        });
    }
}());
