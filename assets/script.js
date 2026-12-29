// When this page is embedded in the Windows desktop shell's Dashboard tab
// (an iframe on a different origin than the shell's own synthetic page), a
// target="_blank" link can't open a normal browser tab the way it does when
// this page is loaded directly - pywebview just shows a blank native popup
// window instead. Route those clicks up to the shell (see its `message`
// listener in windows_shell.html) to open in the user's real browser
// instead. A real browser tab has `window.self === window.top` and this is
// a no-op there, so external links keep working exactly as before.
if (window.self !== window.top) {
    document.addEventListener('click', function (event) {
        var link = event.target.closest && event.target.closest('a[target="_blank"]');
        if (!link) return;
        var href = link.getAttribute('href') || '';
        if (href.indexOf('http://') !== 0 && href.indexOf('https://') !== 0) return;
        event.preventDefault();
        window.top.postMessage({ type: 'shell-open-external', url: link.href }, '*');
    });
}

// ApexCharts uses "MM" for months; the logger date format uses "mm".
function toApexDateFormat(format) {
    return format.replace(/mm/g, 'MM');
}

var chartDateFormat = toApexDateFormat(dateFormat);

var pointsFormatter = new Intl.NumberFormat();

function formatPoints(value) {
    return Number.isFinite(value) ? pointsFormatter.format(value) : String(value ?? '');
}

function formatPointsTick(value, index, chartState) {
    // On a one-point zoom, several ticks can round to the same balance.
    // Label only the closest tick, preferring the lower one on a tie.
    if (chartState && Number.isInteger(index)) {
        var ticks = chartState.globals.yAxisScale[0].result;
        var whole = Math.round(value);
        var distance = Math.abs(value - whole);
        if (Math.abs(ticks[index - 1] - whole) <= distance ||
            Math.abs(ticks[index + 1] - whole) < distance) return '';
    }
    return pointsFormatter.format(Math.round(value));
}

// https://apexcharts.com/javascript-chart-demos/line-charts/zoomable-timeseries/
var options = {
    series: [],
    chart: {
        type: 'area',
        stacked: false,
        height: 490,
        zoom: {
            type: 'x',
            enabled: true,
            autoScaleYaxis: true
        },
        // background: '#2B2D3E',
        foreColor: '#fff'
    },
    dataLabels: {
        enabled: false
    },
    stroke: {
        curve: 'smooth',
    },
    markers: {
        size: 0,
    },
    title: {
        text: 'Channel points (dates are displayed in UTC)',
        align: 'left'
    },
    colors: ["#f9826c"],
    fill: {
        type: 'gradient',
        gradient: {
            shadeIntensity: 1,
            inverseColors: false,
            opacityFrom: 0.5,
            opacityTo: 0,
            stops: [0, 90, 100]
        },
    },
    yaxis: {
        // ApexCharts 3.42 caps ticks at the balance range with a numeric
        // formatter, even at zero range. Pin its usual five intervals.
        tickAmount: 5,
        labels: { formatter: formatPointsTick },
        title: {
            text: 'Channel points'
        },
    },
    xaxis: {
        type: 'datetime',
        labels: {
            datetimeUTC: false,
            format: chartDateFormat
        }
    },
    tooltip: {
        theme: 'dark',
        shared: false,
        x: {
            show: true,
            format: `${chartDateFormat} HH:mm:ss`,
        },
        custom: ({
            series,
            seriesIndex,
            dataPointIndex,
            w
        }) => {
            return (`<div class="apexcharts-active">
                <div class="apexcharts-tooltip-title">${escapeHtml(String(w.globals.seriesNames[seriesIndex] ?? ''))}</div>
                <div class="apexcharts-tooltip-series-group apexcharts-active" style="order: 1; display: flex; padding-bottom: 0px !important;">
                    <div class="apexcharts-tooltip-text">
                        <div class="apexcharts-tooltip-y-group">
                            <span class="apexcharts-tooltip-text-label"><b>Points</b>: ${escapeHtml(formatPoints(series[seriesIndex][dataPointIndex]))}</span><br>
                            <span class="apexcharts-tooltip-text-label"><b>Reason</b>: ${w.globals.seriesZ[seriesIndex][dataPointIndex] ? escapeHtml(String(w.globals.seriesZ[seriesIndex][dataPointIndex])) : ''}</span>
                        </div>
                    </div>
                </div>
                </div>`)
        }
    },
    noData: {
        text: 'Loading...'
    }
};

var chart = new ApexCharts(document.querySelector("#chart"), options);
var chartRendered = false;
var currentStreamer = null;
var pointSeries = [];
var annotations = [];
var streamerRefreshTimeout = null;
var streamerDataRequest = 0;

var streamersList = [];
var sortBy = "Name ascending";
var sortField = 'name';
var dropsRefreshTimeout = null;
var dropsState = { categories: {}, orderedCategories: [] };
var currentDropCategory = null;
var dropsFilter = 'active';
var dropsPage = 1;
var dropsPerPage = 10;
var streamerDeleteSelectionMode = false;
var selectedStreamerAnalytics = new Set();
var lastStreamerCheckboxIndex = null;
var pendingDeleteStreamers = [];
var analyticsDeleteInProgress = false;
var pointsLoaded = false;
var dropsLoaded = false;
var configLoaded = false;
var logsLoaded = false;
var webConfigState = null;
// The Config tab fields the user changed since they were last drawn
// (createConfigEdits() in config_edits.js).
var configEdits = createConfigEdits();
// Streamer and category orders dragged but not saved yet.
var pendingOrders = createPendingOrders();
// Sends /config requests one at a time (createConfigRequests() in
// config_edits.js), so an older reply never draws over a newer one.
var CONFIG_REQUEST_TIMEOUT_MS = 60 * 1000;
// A save that gets no answer is followed straight away by a reload naming
// its request id: the miner answers that reload once the save is written, or
// once it has made sure the save never will be (config_requests.py).
var configRequests = createConfigRequests({
    edits: configEdits,
    timeoutMs: CONFIG_REQUEST_TIMEOUT_MS,
    send: function (payload, requestId) {
        if (payload === null) {
            return $.ajax({
                url: requestId ? `/config?request_id=${encodeURIComponent(requestId)}` : '/config',
                dataType: 'json'
            });
        }
        return $.ajax({
            url: '/config',
            method: 'POST',
            contentType: 'application/json',
            headers: requestId ? { 'X-Config-Request-Id': requestId } : {},
            data: JSON.stringify(payload)
        });
    },
    render: function (config) {
        renderWebConfig(config);
    },
    // The reload the queue makes after a failed action.
    reloaded: function (result) {
        reportConfigLoad(result);
    }
});

// Variable to keep track of whether auto-update log is active
var autoUpdateLog = true;

// Variable to keep track of the last received log index
var lastReceivedLogIndex = 0;
var initialLogTailBytes = 128 * 1024;
// The markup's initial #log-content text is only a placeholder shown before
// the first real response arrives - cleared on that first response instead
// of staying glued above the real tail forever.
var logPlaceholderCleared = false;
// The log request in flight and the timer for the next poll, so pausing and
// resuming can't start a second polling loop alongside the first.
var logRequest = null;
var logPollTimer = null;
// See assets/tail_buffer.js for why this is bounded rather than an
// ever-growing string.
var LOG_DISPLAY_MAX_CHARS = 1024 * 1024;
var logTailBuffer = createTailBuffer(LOG_DISPLAY_MAX_CHARS);

// Load a recent tail first, then request only entries appended after it.
// Lazily started the first time the Logs tab is opened, then keeps polling
// in the background (like the Drops/Now Watching refreshes) until paused.
function getLog() {
    if (logRequest !== null) return;
    clearTimeout(logPollTimer);
    logPollTimer = null;
    logRequest = $.ajax({
        url: `/log?lastIndex=${lastReceivedLogIndex}&tailBytes=${initialLogTailBytes}`,
        // Only one request runs at a time, so one that never settles (a
        // suspended PC, a proxy dropping the connection) must time out
        // instead of stopping polling for good.
        timeout: Math.max(30000, 3 * logPollInterval),
    }).done(function (data, _status, xhr) {
        if (!logPlaceholderCleared) {
            logTailBuffer = createTailBuffer(LOG_DISPLAY_MAX_CHARS);
            logPlaceholderCleared = true;
        }
        // Logs contain Twitch-controlled text (for example prediction
        // titles), so never interpret them as HTML - .text() sets it as a
        // single text node rather than parsing markup.
        $("#log-content").text(logTailBuffer.append(data));
        // Scroll to the bottom of the log content
        $("#log-content").scrollTop($("#log-content")[0].scrollHeight);

        // Update the last received log index
        const nextPosition = Number(xhr.getResponseHeader("X-Log-Position"));
        if (Number.isSafeInteger(nextPosition) && nextPosition >= 0) {
            lastReceivedLogIndex = nextPosition;
        }
    }).fail(function (xhr) {
        if (xhr.status === 404 && xhr.getResponseHeader("X-Log-Unavailable") === "disabled") {
            // There is no log file to tail: show why and pause, so the
            // button offers resume instead of claiming to poll.
            $("#log-content").text(xhr.responseText);
            // The message replaced the pane, so a later resume loads a fresh
            // tail instead of appending to the old one.
            logPlaceholderCleared = false;
            lastReceivedLogIndex = 0;
            autoUpdateLog = false;
            $('#auto-update-log').text('▶️');
        }
    }).always(function () {
        logRequest = null;
        // A rollover can briefly replace the active log between polls.
        // Retry transient failures without advancing the byte position.
        if (autoUpdateLog) {
            logPollTimer = setTimeout(getLog, logPollInterval);
        }
    });
}

function startLogPolling() {
    if (logsLoaded) return;
    logsLoaded = true;
    getLog();
}

function showAnalyticsLoadError(message, details) {
    console.error(`[analytics] ${message}`, details || '');
    $('#analytics-load-error').text(message).show();
}

function clearAnalyticsLoadError() {
    if (pointsLoaded && dropsLoaded) {
        $('#analytics-load-error').text('').hide();
    }
}

function switchDashboardTab(tabName) {
    var isPoints = tabName === 'points';
    var isDrops = tabName === 'drops';
    var isConfig = tabName === 'config';
    var isLogs = tabName === 'logs';
    $('#points-panel').toggle(isPoints);
    $('#drops-panel').toggle(isDrops);
    $('#config-panel').toggle(isConfig);
    $('#logs-panel').toggle(isLogs);

    $('#tab-points').toggleClass('is-link', isPoints);
    $('#tab-drops').toggleClass('is-link', isDrops);
    $('#tab-config').toggleClass('is-link', isConfig);
    $('#tab-logs').toggleClass('is-link', isLogs);

    safeStorage.setItem('dashboardTab', tabName);

    if (isConfig && !configLoaded) loadWebConfig();
    if (isLogs && !logsLoaded) startLogPolling();

    // ApexCharts cannot reliably place annotations while its panel is hidden.
    // Reapply them after Points becomes visible, including when the page was
    // refreshed with the Drops tab saved in localStorage.
    if (isPoints && chartRendered) {
        window.requestAnimationFrame(function () {
            renderPointsChart();
            window.dispatchEvent(new Event('resize'));
        });
    }
}

var startDate = new Date();
startDate.setDate(startDate.getDate() - daysAgo);
var endDate = new Date();

$(document).ready(function () {
    var savedDarkMode = safeStorage.getItem('dark-mode');
    if (savedDarkMode === null) {
        savedDarkMode = 'true';
        safeStorage.setItem('dark-mode', savedDarkMode);
    }
    $('#dark-mode').prop('checked', savedDarkMode === 'true');
    $('#dark-theme').prop('disabled', savedDarkMode !== 'true');

    var savedDashboardTab = safeStorage.getItem('dashboardTab') || 'points';
    // A caller embedding this page (e.g. the Windows desktop shell's first-run
    // Config view) can force the initial tab via a URL hash, bypassing
    // whatever was last saved for this browser profile.
    var requestedTab = (window.location.hash || '').replace('#', '');
    if (['points', 'drops', 'config', 'logs'].includes(requestedTab)) {
        savedDashboardTab = requestedTab;
    }
    dropsFilter = safeStorage.getItem('dropsFilter') || 'active';
    $('#drops-filter').val(dropsFilter);

    $('#auto-update-log').click(() => {
        autoUpdateLog = !autoUpdateLog;
        $('#auto-update-log').text(autoUpdateLog ? '⏸️' : '▶️');

        if (autoUpdateLog) {
            // A request still in flight carries on polling by itself.
            getLog();
        } else {
            clearTimeout(logPollTimer);
            logPollTimer = null;
        }
    });

    // Retrieve the saved header visibility preference from localStorage
    var headerVisibility = safeStorage.getItem('headerVisibility');

    // Set the initial header visibility based on the saved preference or default to 'visible'
    if (headerVisibility === 'hidden') {
        $('#toggle-header').prop('checked', false);
        $('#header').hide();
        $('body').addClass('header-hidden');
    } else {
        $('#toggle-header').prop('checked', true);
        $('#header').show();
        $('body').removeClass('header-hidden');
    }

    // Handle the toggle header change event
    $('#toggle-header').change(function () {
        if (this.checked) {
            $('#header').show();
            $('body').removeClass('header-hidden');
            // Save the header visibility preference as 'visible' in localStorage
            safeStorage.setItem('headerVisibility', 'visible');
        } else {
            $('#header').hide();
            $('body').addClass('header-hidden');
            // Save the header visibility preference as 'hidden' in localStorage
            safeStorage.setItem('headerVisibility', 'hidden');
        }
    });

    // ApexCharts must initialize while its container is visible. If the saved
    // tab is Drops, hide Points only after chart initialization completes.
    chart.render().then(function () {
        chartRendered = true;
        // A tab saved by an optional script (History) that did not load this
        // time has no button or panel; open Points instead of nothing.
        if (!document.getElementById('tab-' + savedDashboardTab)) {
            savedDashboardTab = 'points';
        }
        switchDashboardTab(savedDashboardTab);
    });

    if (!safeStorage.getItem("annotations")) safeStorage.setItem("annotations", true);
    if (!safeStorage.getItem("sort-by")) safeStorage.setItem("sort-by", "Name ascending");

    // Restore settings from localStorage on page load
    $('#annotations').prop("checked", safeStorage.getItem("annotations") === "true");

    // Handle the annotation toggle click event
    $('#annotations').click(() => {
        var isChecked = $('#annotations').prop("checked");
        safeStorage.setItem("annotations", isChecked);
        updateAnnotations();
    });

    // Handle the dark mode toggle click event
    $('#dark-mode').click(() => {
        var isChecked = $('#dark-mode').prop("checked");
        safeStorage.setItem("dark-mode", isChecked);
        toggleDarkMode();
    });

    $('#startDate').val(formatDate(startDate));
    $('#endDate').val(formatDate(endDate));

    $('#delete-streamer-analytics').click(toggleStreamerAnalyticsDeletion);
    $('#cancel-streamer-analytics-selection').click(function () {
        setStreamerDeleteSelectionMode(false);
    });
    $('#analytics-delete-modal-cancel').click(closeAnalyticsDeleteModal);
    $('#analytics-delete-modal-confirm').click(confirmStreamerAnalyticsDeletion);
    $('#analytics-delete-modal').click(function (event) {
        if (event.target === this) closeAnalyticsDeleteModal();
    });
    setupConfirmDialog();
    $('#add-streamer-form').submit(function (event) {
        event.preventDefault();
        addWebConfigValue('streamers', $('#new-streamer'));
    });
    $('#add-category-form').submit(function (event) {
        event.preventDefault();
        addWebConfigValue('categories', $('#new-category'));
    });
    // Typing in a Config tab field, or changing a switch or a list, marks it
    // edited, so redrawing the tab after another section's save keeps it.
    $('#config-panel').on('input change', 'input, select', function () {
        if (!$(this).closest('.config-add-form').length) {
            configEdits.mark(editKeyOf(this));
        }
    });
    $('#config-panel').on('change', '[data-notification-enabled]', function () {
        showNotificationEnabled($(this).closest('.notification-config'));
    });
    setupStreamerSettingsDialog();
    $('#category-settings-form').submit(saveCategorySettings);
    $('#source-settings-form').submit(saveSourceSettings);
    $('#logging-settings-form').submit(saveLoggingSettings);
    $('#update-settings-form').submit(saveUpdateSettings);
    $('#login-settings-form').submit(saveLoginSettings);
    $('#history-settings-form').submit(saveHistorySettings);
    $('#update-check-startup-only').change(toggleUpdateInterval);
    $('#restart-miner').on('click', restartMiner);
    $('#dismiss-update-banner').click(dismissUpdateBanner);
    $(document).keydown(function (event) {
        if (event.key === 'Escape') closeAnalyticsDeleteModal();
    });

    sortBy = safeStorage.getItem("sort-by");
    if (sortBy.includes("Points")) sortField = 'points';
    else if (sortBy.includes("Last activity")) sortField = 'last_activity';
    else sortField = 'name';
    $('#sorting-by').text(sortBy);
    getStreamers();
    getDropsByCategory();
    getNowWatching();

    updateAnnotations();
    toggleDarkMode();

});

function dismissUpdateBanner() {
    var banner = $('#update-available-banner');
    var version = banner.data('version');
    if (!version) return;
    document.cookie = `${updateDismissalCookie}=${encodeURIComponent(version)}; Max-Age=31536000; Path=/; SameSite=Lax`;
    banner.fadeOut(200);
}

function formatDate(date) {
    var d = new Date(date),
        month = '' + (d.getMonth() + 1),
        day = '' + d.getDate(),
        year = d.getFullYear();

    if (month.length < 2) month = '0' + month;
    if (day.length < 2) day = '0' + day;

    return [year, month, day].join('-');
}

function formatDisplayDate(date) {
    var d = new Date(date);
    if (isNaN(d.getTime())) return '';

    var values = {
        yyyy: String(d.getFullYear()),
        yy: String(d.getFullYear()).slice(-2),
        mm: String(d.getMonth() + 1).padStart(2, '0'),
        dd: String(d.getDate()).padStart(2, '0')
    };
    return dateFormat.replace(/yyyy|yy|mm|dd/g, function (token) {
        return values[token];
    });
}

function changeStreamer(streamer, index) {
    if (!streamer) {
        currentStreamer = null;
        pointSeries = [];
        annotations = [];
        safeStorage.removeItem("selectedStreamer");
        updateStreamerDeleteControls();
        options.title.text = 'Channel points (dates are displayed in UTC)';
        renderPointsChart();
        return;
    }

    $("li").removeClass("is-active")
    $("li").eq(index - 1).addClass('is-active');
    currentStreamer = streamer;
    updateStreamerDeleteControls();

    // Update the chart title with the current streamer's name
    options.title.text = `${streamer.replace(".json", "")}'s channel points (dates are displayed in UTC)`;
    if (chartRendered && !$('#points-panel').is(':hidden')) {
        chart.updateOptions({ title: options.title }, false, false);
    }

    // Save the selected streamer in localStorage
    safeStorage.setItem("selectedStreamer", currentStreamer);

    getStreamerData(streamer);
}

function getStreamerData(streamer) {
    if (streamerRefreshTimeout) {
        clearTimeout(streamerRefreshTimeout);
        streamerRefreshTimeout = null;
    }

    if (streamer && currentStreamer == streamer) {
        var request = ++streamerDataRequest;
        $.getJSON(`./json/${streamer}`, {
            startDate: formatDate(startDate),
            endDate: formatDate(endDate)
        }, function (response) {
            // Ignore a response for a range or streamer that has since changed.
            if (request !== streamerDataRequest || currentStreamer !== streamer) return;

            pointSeries = response["series"] || [];
            annotations = response["annotations"];
            renderPointsChart();
            streamerRefreshTimeout = setTimeout(function () {
                getStreamerData(streamer);
            }, 300000); // 5 minutes
        });
    }
}

function getAllStreamersData() {
    $.getJSON(`./json_all`, function (response) {
        for (var i in response) {
            chart.appendSeries({
                name: response[i]["name"].replace(".json", ""),
                data: response[i]["data"]["series"]
            }, true)
        }
    });
}

function getStreamers() {
    $.getJSON('streamers', function (response) {
        pointsLoaded = true;
        clearAnalyticsLoadError();
        console.debug('[analytics] Points response', response);
        streamersList = response;
        sortStreamers();
        var availableStreamers = new Set(streamersList.map(streamer => streamer.name));
        selectedStreamerAnalytics = new Set(
            Array.from(selectedStreamerAnalytics).filter(streamer => availableStreamers.has(streamer))
        );
        if (streamersList.length === 0) streamerDeleteSelectionMode = false;

        // Restore the selected streamer from localStorage on page load
        var selectedStreamer = safeStorage.getItem("selectedStreamer");

        if (selectedStreamer && streamersList.some(streamer => streamer.name === selectedStreamer)) {
            currentStreamer = selectedStreamer;
        } else {
            // If no selected streamer is found, default to the first streamer in the list
            currentStreamer = streamersList.length > 0 ? streamersList[0].name : null;
            if (currentStreamer) safeStorage.setItem("selectedStreamer", currentStreamer);
            else safeStorage.removeItem("selectedStreamer");
        }

        // Ensure the selected streamer is still active and scrolled into view
        renderStreamers();
    }).fail(function (xhr, status, error) {
        pointsLoaded = false;
        showAnalyticsLoadError(
            `Points failed to load (${xhr.status || status}): ${error || xhr.responseText || 'Unknown error'}`,
            xhr.responseText
        );
    });
}

function renderStreamers() {
    $("#streamers-list").empty();
    streamersList.forEach((streamer, index) => {
        var isActive = currentStreamer === streamer.name;
        if (!isActive && safeStorage.getItem("selectedStreamer") === null && index === 0) {
            isActive = true;
            currentStreamer = streamer.name;
        }

        var listItem = $('<li>').attr('id', `streamer-${index}`).toggleClass('is-active', isActive);
        var row = $('<div>').addClass('streamer-list-row');
        if (streamerDeleteSelectionMode) {
            var checkbox = $('<input>')
                .attr({
                    type: 'checkbox',
                    'aria-label': `Select ${streamer.name.replace(".json", "")} analytics data`,
                    'data-index': index
                })
                .addClass('streamer-delete-checkbox')
                .prop('checked', selectedStreamerAnalytics.has(streamer.name))
                .click(function (event) {
                    handleStreamerAnalyticsSelection(event, index, streamer.name);
                });
            row.append(checkbox);
        }

        var streamerLink = $('<a>').attr('href', '#').click(function (event) {
            event.preventDefault();
            changeStreamer(streamer.name, index + 1);
        });
        streamerLink.append(
            $('<span>').addClass('streamer-name').text(streamer.name.replace(".json", ""))
        );
        if (sortField == 'points') {
            streamerLink.append($('<span>').addClass('streamer-sort-value').text(formatPoints(streamer.points)));
        } else if (sortField == 'last_activity') {
            streamerLink.append(
                $('<span>').addClass('streamer-sort-value').text(formatDisplayDate(streamer.last_activity))
            );
        }
        row.append(streamerLink);
        listItem.append(row);
        $("#streamers-list").append(listItem);
        if (isActive) {
            // Scroll the selected streamer into view
            listItem[0].scrollIntoView({
                behavior: 'smooth',
                block: 'center'
            });
        }
    });

    changeStreamer(currentStreamer, streamersList.findIndex(streamer => streamer.name === currentStreamer) + 1);
    updateStreamerDeleteControls();
}

function toggleStreamerAnalyticsDeletion() {
    if (!streamerDeleteSelectionMode) {
        if (streamersList.length > 0) setStreamerDeleteSelectionMode(true);
        return;
    }
    if (selectedStreamerAnalytics.size === 0) return;

    pendingDeleteStreamers = streamersList
        .filter(streamer => selectedStreamerAnalytics.has(streamer.name))
        .map(streamer => streamer.name);
    var displayNames = pendingDeleteStreamers.map(streamer => streamer.replace(".json", ""));
    var displayPreview = displayNames.slice(0, 5).join(', ');
    if (displayNames.length > 5) displayPreview += `, and ${displayNames.length - 5} more`;
    var streamerLabel = displayNames.length === 1
        ? displayNames[0]
        : `${displayNames.length} streamers (${displayPreview})`;
    $('#analytics-delete-modal').removeClass('is-error').addClass('is-active').attr('aria-hidden', 'false');
    $('#analytics-delete-modal .analytics-modal-icon i').attr('class', 'fas fa-trash-alt');
    $('#analytics-delete-modal-title').text('Delete analytics data?');
    $('#analytics-delete-modal-message').text(`Permanently delete all analytics history for ${streamerLabel}?`);
    $('#analytics-delete-modal-note').show();
    $('#analytics-delete-modal-cancel').show();
    $('#analytics-delete-modal-confirm').removeClass('is-loading').addClass('is-danger').text('Delete selected data').prop('disabled', false);
    $('#analytics-delete-modal-cancel').prop('disabled', false).focus();
}

function setStreamerDeleteSelectionMode(enabled) {
    streamerDeleteSelectionMode = enabled;
    selectedStreamerAnalytics.clear();
    lastStreamerCheckboxIndex = null;
    renderStreamers();
}

function handleStreamerAnalyticsSelection(event, index, streamer) {
    var isChecked = event.currentTarget.checked;
    if (event.shiftKey && lastStreamerCheckboxIndex !== null) {
        var start = Math.min(lastStreamerCheckboxIndex, index);
        var end = Math.max(lastStreamerCheckboxIndex, index);
        for (var currentIndex = start; currentIndex <= end; currentIndex++) {
            var currentStreamerName = streamersList[currentIndex].name;
            if (isChecked) selectedStreamerAnalytics.add(currentStreamerName);
            else selectedStreamerAnalytics.delete(currentStreamerName);
            $(`.streamer-delete-checkbox[data-index="${currentIndex}"]`).prop('checked', isChecked);
        }
    } else if (isChecked) {
        selectedStreamerAnalytics.add(streamer);
    } else {
        selectedStreamerAnalytics.delete(streamer);
    }

    lastStreamerCheckboxIndex = index;
    updateStreamerDeleteControls();
}

function updateStreamerDeleteControls() {
    var selectedCount = selectedStreamerAnalytics.size;
    var buttonLabel = streamerDeleteSelectionMode
        ? `Delete selected (${selectedCount})`
        : 'Delete analytics data';
    $('#delete-streamer-analytics .delete-streamer-button-label').text(buttonLabel);
    $('#delete-streamer-analytics')
        .prop('disabled', analyticsDeleteInProgress || streamersList.length === 0 || (streamerDeleteSelectionMode && selectedCount === 0))
        .attr('title', streamerDeleteSelectionMode
            ? 'Permanently delete the selected analytics data'
            : 'Select streamer analytics data to delete');
    $('#cancel-streamer-analytics-selection').toggle(streamerDeleteSelectionMode);
    $('#streamer-selection-hint').toggle(streamerDeleteSelectionMode);
}

// Generic in-page replacement for window.confirm(), used for destructive
// dashboard actions (e.g. removing a streamer/category). Browsers can block
// or auto-dismiss repeated native confirm() popups, which silently breaks
// these actions, so this renders an actual dialog in the page instead.
var confirmDialogCallback = null;
// options.onCancel: run after Cancel, Escape or a click on the backdrop.
var confirmDialogCancel = null;
// While it is shown over another dialog (options.over): that dialog and the
// inert state it and #confirm-modal had before, put back on close.
var confirmDialogLayer = null;

function setupConfirmDialog() {
    $('#confirm-modal-cancel').on('click', cancelConfirmDialog);
    $('#confirm-modal-confirm').on('click', function () {
        var callback = confirmDialogCallback;
        closeConfirmDialog();
        if (callback) callback();
    });
    $('#confirm-modal').on('click', function (event) {
        if (event.target === this) cancelConfirmDialog();
    });
    $(document).on('keydown', function (event) {
        if (event.key === 'Escape' && $('#confirm-modal').hasClass('is-active')) cancelConfirmDialog();
    });
    $('#confirm-modal').on('keydown', keepConfirmDialogFocus);
}

// Tab and Shift+Tab stay on the question's buttons while it is shown, alone
// or over the Configure dialog (whose own Tab handling leaves the keys to
// it then, keepStreamerSettingsFocus()): the focus can't leave an
// aria-modal dialog for the page or the browser's controls.
function keepConfirmDialogFocus(event) {
    var modal = $('#confirm-modal');
    if (event.key !== 'Tab' || !modal.hasClass('is-active')) return;
    var focusable = modal.find('button, input, select, textarea, a[href]').filter(function () {
        return !this.disabled && this.offsetParent !== null;
    }).get();
    if (!focusable.length) {
        event.preventDefault();
        return;
    }
    var first = focusable[0];
    var last = focusable[focusable.length - 1];
    var at = focusable.indexOf(document.activeElement);
    if (event.shiftKey && at <= 0) {
        // From the first button, or from the dialog itself: the last.
        event.preventDefault();
        last.focus();
    } else if (!event.shiftKey && (at === -1 || at === focusable.length - 1)) {
        event.preventDefault();
        first.focus();
    }
}

// options: title, message, confirmLabel, onConfirm, and optionally onCancel
// and over, an open dialog (selector or node) to show this one on top of.
function showConfirmDialog(options) {
    // One at a time: a new question replaces one still shown.
    closeConfirmDialog();
    confirmDialogCallback = options.onConfirm;
    confirmDialogCancel = options.onCancel || null;
    $('#confirm-modal-title').text(options.title);
    $('#confirm-modal-message').text(options.message);
    $('#confirm-modal-confirm').text(options.confirmLabel || 'Remove');
    var modal = $('#confirm-modal');
    if (options.over) {
        // The dialog below made the rest of the page, this one included,
        // inert: this one takes the clicks and keys until it closes.
        var below = $(options.over)[0];
        confirmDialogLayer = { below: below, belowInert: below.inert === true, modalInert: modal[0].inert === true };
        below.inert = true;
        modal[0].inert = false;
        // It comes before the dialog below in the page (style.css).
        modal.addClass('is-stacked');
    }
    modal.addClass('is-active').attr('aria-hidden', 'false');
    $('#confirm-modal-cancel').focus();
}

function closeConfirmDialog() {
    confirmDialogCallback = null;
    confirmDialogCancel = null;
    var modal = $('#confirm-modal');
    if (confirmDialogLayer) {
        confirmDialogLayer.below.inert = confirmDialogLayer.belowInert;
        modal[0].inert = confirmDialogLayer.modalInert;
        modal.removeClass('is-stacked');
        confirmDialogLayer = null;
    }
    modal.removeClass('is-active').attr('aria-hidden', 'true');
}

// Cancel, Escape or a click on the backdrop.
function cancelConfirmDialog() {
    var onCancel = confirmDialogCancel;
    closeConfirmDialog();
    if (onCancel) onCancel();
}

function closeAnalyticsDeleteModal() {
    if (analyticsDeleteInProgress) return;

    pendingDeleteStreamers = [];
    $('#analytics-delete-modal').removeClass('is-active is-error').attr('aria-hidden', 'true');
    $('#delete-streamer-analytics').focus();
}

function showAnalyticsDeleteError(message) {
    analyticsDeleteInProgress = false;
    pendingDeleteStreamers = [];
    $('#analytics-delete-modal').addClass('is-error');
    $('#analytics-delete-modal .analytics-modal-icon i').attr('class', 'fas fa-exclamation-triangle');
    $('#analytics-delete-modal-title').text('Could not delete analytics data');
    $('#analytics-delete-modal-message').text(message);
    $('#analytics-delete-modal-note').hide();
    $('#analytics-delete-modal-cancel').hide();
    $('#analytics-delete-modal-confirm').removeClass('is-loading is-danger').text('Close').prop('disabled', false).focus();
    updateStreamerDeleteControls();
}

function confirmStreamerAnalyticsDeletion() {
    if ($('#analytics-delete-modal').hasClass('is-error')) {
        closeAnalyticsDeleteModal();
        return;
    }
    if (pendingDeleteStreamers.length === 0 || analyticsDeleteInProgress) return;

    var streamers = pendingDeleteStreamers.slice();
    analyticsDeleteInProgress = true;
    $('#analytics-delete-modal-cancel').prop('disabled', true);
    $('#analytics-delete-modal-confirm').addClass('is-loading').prop('disabled', true);
    $('#delete-streamer-analytics').prop('disabled', true);
    var deleteRequests = streamers.map(streamer => $.ajax({
        url: `streamers/${encodeURIComponent(streamer)}`,
        method: 'DELETE'
    }));
    Promise.allSettled(deleteRequests).then(function (results) {
        var deletedStreamers = streamers.filter((_streamer, index) => results[index].status === 'fulfilled');
        var failedStreamers = streamers.filter((_streamer, index) => results[index].status === 'rejected');
        if (deletedStreamers.length > 0) {
            // The optional History tab shows these streamers' History, which
            // the delete removed too.
            window.dispatchEvent(new CustomEvent('analytics-streamers-deleted', {
                detail: { streamers: deletedStreamers }
            }));
        }

        if (deletedStreamers.includes(currentStreamer)) {
            if (streamerRefreshTimeout) {
                clearTimeout(streamerRefreshTimeout);
                streamerRefreshTimeout = null;
            }
            streamerDataRequest++;
            safeStorage.removeItem("selectedStreamer");
            currentStreamer = null;
        }

        analyticsDeleteInProgress = false;
        $('#analytics-delete-modal-cancel').prop('disabled', false);
        if (failedStreamers.length === 0) {
            closeAnalyticsDeleteModal();
            streamerDeleteSelectionMode = false;
            selectedStreamerAnalytics.clear();
            lastStreamerCheckboxIndex = null;
        } else {
            selectedStreamerAnalytics = new Set(failedStreamers);
            var failureMessage = deletedStreamers.length > 0
                ? `Deleted ${deletedStreamers.length} selection(s), but ${failedStreamers.length} could not be deleted. Please try again.`
                : 'Unable to delete the selected analytics data. Please try again.';
            showAnalyticsDeleteError(failureMessage);
        }
        getStreamers();
    });
}

function sortStreamers() {
    streamersList = streamersList.sort((a, b) => {
        return (a[sortField] > b[sortField] ? 1 : -1) * (sortBy.includes("ascending") ? 1 : -1);
    });
}

function changeSortBy(option) {
    sortBy = option.innerText.trim();
    if (sortBy.includes("Points")) sortField = 'points'
    else if (sortBy.includes("Last activity")) sortField = 'last_activity'
    else sortField = 'name';
    lastStreamerCheckboxIndex = null;
    sortStreamers();
    renderStreamers();
    $('#sorting-by').text(sortBy);
    safeStorage.setItem("sort-by", sortBy);
}

function updateAnnotations() {
    if (!chartRendered || $('#points-panel').is(':hidden')) return;

    if ($('#annotations').prop("checked") === true) {
        clearAnnotations()
        if (annotations && annotations.length > 0)
            annotations.forEach((annotation, index) => {
                annotations[index]['id'] = `id-${index}`
                chart.addXaxisAnnotation(annotation, true)
            })
    } else clearAnnotations()
}

function renderPointsChart() {
    if (!chartRendered || $('#points-panel').is(':hidden')) return;

    var series = currentStreamer ? [{
        name: currentStreamer.replace(".json", ""),
        data: pointSeries
    }] : [];

    chart.updateOptions({ title: options.title }, false, false)
        .then(function () {
            return chart.updateSeries(series, true);
        })
        .then(function () {
            updateAnnotations();
        });
}

function clearAnnotations() {
    if (!chartRendered) return;

    if (annotations && annotations.length > 0)
        annotations.forEach((annotation, index) => {
            chart.removeAnnotation(annotation['id'])
        })
    chart.clearAnnotations();
}

var nowWatchingRefreshTimeout = null;

function renderNowWatching(entries) {
    var list = $('#now-watching-list');
    list.empty();

    if (!entries || entries.length === 0) {
        list.text('Not currently watching anything.');
        return;
    }

    entries.forEach(function (entry) {
        var line = $('<div class="now-watching-entry"></div>');
        var balance = Number.isFinite(entry.channel_points) ? ` (${formatPoints(entry.channel_points)})` : '';

        if ((entry.reason === 'drops' || entry.reason === 'badge') && entry.game) {
            var label = entry.reason === 'badge' ? 'Badge campaign' : 'Drops';
            var link = $('<a href="#"></a>').text(
                `Currently watching ${entry.username} for ${label} — ${entry.game}`
            );
            link.on('click', function (e) {
                e.preventDefault();
                switchDashboardTab('drops');
                var matchedCategory = findDropCategoryForNowWatching(entry);
                if (matchedCategory) {
                    changeDropCategory(matchedCategory);
                }
            });
            line.append(link);
        } else if (entry.reason === 'drops' || entry.reason === 'badge') {
            var label2 = entry.reason === 'badge' ? 'Badge campaign' : 'Drops';
            line.text(`Currently watching ${entry.username} for ${label2}`);
        } else if (entry.reason === 'streak') {
            line.text(`Currently watching ${entry.username} for watch streak${balance}`);
        } else {
            line.text(`Currently watching ${entry.username} for points${balance}`);
        }

        list.append(line);
    });
}

function getNowWatching() {
    $.getJSON('./now_watching', function (response) {
        renderNowWatching(response);
        if (nowWatchingRefreshTimeout) {
            clearTimeout(nowWatchingRefreshTimeout);
        }
        nowWatchingRefreshTimeout = setTimeout(getNowWatching, logPollInterval);
    }).fail(function () {
        renderNowWatching([]);
        if (nowWatchingRefreshTimeout) {
            clearTimeout(nowWatchingRefreshTimeout);
        }
        nowWatchingRefreshTimeout = setTimeout(getNowWatching, logPollInterval);
    });
}

function getDropsByCategory() {
    $.getJSON('./drops_by_category', function (response) {
        dropsLoaded = true;
        clearAnalyticsLoadError();
        console.debug('[analytics] Drops response', response);
        renderDropsByCategory(response);
        if (dropsRefreshTimeout) {
            clearTimeout(dropsRefreshTimeout);
        }
        dropsRefreshTimeout = setTimeout(function () {
            getDropsByCategory();
        }, refresh);
    }).fail(function (xhr, status, error) {
        dropsLoaded = false;
        showAnalyticsLoadError(
            `Drops failed to load (${xhr.status || status}): ${error || xhr.responseText || 'Unknown error'}`,
            xhr.responseText
        );
        renderDropsByCategory({ drops: [] });
        if (dropsRefreshTimeout) {
            clearTimeout(dropsRefreshTimeout);
        }
        dropsRefreshTimeout = setTimeout(function () {
            getDropsByCategory();
        }, refresh);
    });
}

function getDropTimestamp(drop) {
    if (drop && drop.x) {
        return drop.x;
    }
    if (drop && drop.datetime) {
        var parsed = Date.parse(drop.datetime);
        if (!isNaN(parsed)) return parsed;
    }
    return 0;
}

function getDropProgressPercent(drop) {
    if (!drop) return 0;

    var progress = Number(drop.percentage_progress);
    if (!isNaN(progress)) {
        return progress;
    }

    var currentMinutes = Number(drop.current_minutes_watched || 0);
    var requiredMinutes = Number(drop.minutes_required || 0);
    if (requiredMinutes > 0) {
        return (currentMinutes / requiredMinutes) * 100;
    }

    return 0;
}

function compareDropsForTable(a, b) {
    var primaryDiff = getDropTimestamp(b) - getDropTimestamp(a);
    if (primaryDiff !== 0) {
        return primaryDiff;
    }

    var progressDiff = getDropProgressPercent(a) - getDropProgressPercent(b);
    if (progressDiff !== 0) {
        return progressDiff;
    }

    return (b.current_minutes_watched || 0) - (a.current_minutes_watched || 0);
}

function getDropEndTimestamp(drop) {
    if (!drop) return -1;

    var rawEnd = drop.drop_end_at || drop.end_at || drop.ends_at || drop.endAt || null;
    if (rawEnd) {
        var parsed = Date.parse(rawEnd);
        if (!isNaN(parsed)) return parsed;

        // Handle legacy values missing timezone marker (treat as UTC).
        if (typeof rawEnd === 'string' && /^[0-9]{4}-[0-9]{2}-[0-9]{2}T/.test(rawEnd) && !rawEnd.endsWith('Z')) {
            parsed = Date.parse(`${rawEnd}Z`);
            if (!isNaN(parsed)) return parsed;
        }
    }
    return -1;
}

function getDropStatusSortPriority(drop, now) {
    var status = String(drop.status || '').toLowerCase();
    var currentMinutes = drop.current_minutes_watched || 0;
    var requiredMinutes = drop.minutes_required || 0;
    var endTimestamp = getDropEndTimestamp(drop);
    var isExpired = endTimestamp !== -1 && endTimestamp < now;
    var isCompleted = requiredMinutes > 0 && currentMinutes >= requiredMinutes;

    if (drop.failed_to_achieve === true || (isExpired && !isCompleted && status !== 'captured')) {
        return 3;
    }
    if (status === 'in_progress' || (!isCompleted && currentMinutes > 0)) {
        return 0;
    }
    if (status === 'captured' || isCompleted) {
        return 2;
    }
    return 1;
}

function getFilteredDropsForCategory(category) {
    var drops = (dropsState.categories[category] || []).slice();
    var now = Date.now();

    if (dropsFilter === 'active') {
        drops = drops.filter((drop) => {
            var endTs = getDropEndTimestamp(drop);
            return endTs === -1 || endTs >= now;
        });
    } else if (dropsFilter === 'last_30' || dropsFilter === 'last_60' || dropsFilter === 'last_90') {
        var days = parseInt(dropsFilter.split('_')[1], 10);
        var cutoff = now - (days * 24 * 60 * 60 * 1000);
        drops = drops.filter((drop) => getDropTimestamp(drop) >= cutoff);
    }

    // Collapse repeated snapshots so each drop appears once using the latest data.
    // Keyed on drop_id alone where available: the same drop_id can be recorded
    // under different item_name values across its lifecycle (a friendly display
    // name while actively watched vs. a shorter internal name from the periodic
    // full-inventory sync), so including item_name/item_art_url in the key let a
    // completed drop's later "captured" snapshot land under a different key than
    // its earlier "in_progress" snapshot - leaving a stale, never-collapsing
    // "in progress" ghost row next to the real completed one. Only fall back to
    // the old composite key when drop_id itself is missing.
    var dedupedDropsById = {};
    drops.forEach((drop) => {
        var dropKey = drop.drop_id
            ? ['id', drop.drop_id, category || 'unknown'].join('|')
            : [
                  '',
                  drop.item_art_url || '',
                  drop.item_name || 'unknown',
                  drop.campaign || 'unknown',
                  category || 'unknown',
              ].join('|');
        var existing = dedupedDropsById[dropKey];
        if (!existing || getDropTimestamp(drop) > getDropTimestamp(existing)) {
            // Keep a known expiry date when the newer snapshot is missing it.
            if (existing && !drop.drop_end_at && existing.drop_end_at) {
                drop.drop_end_at = existing.drop_end_at;
            }
            dedupedDropsById[dropKey] = drop;
        } else if (existing && !existing.drop_end_at && drop.drop_end_at) {
            existing.drop_end_at = drop.drop_end_at;
        }
    });
    drops = Object.values(dedupedDropsById);

    drops.sort((a, b) => {
        var aEndTimestamp = getDropEndTimestamp(a);
        var bEndTimestamp = getDropEndTimestamp(b);
        var aCampaignClosed = aEndTimestamp !== -1 && aEndTimestamp < now;
        var bCampaignClosed = bEndTimestamp !== -1 && bEndTimestamp < now;
        if (aCampaignClosed !== bCampaignClosed) {
            return aCampaignClosed ? 1 : -1;
        }

        var statusDiff = getDropStatusSortPriority(a, now) - getDropStatusSortPriority(b, now);
        if (statusDiff !== 0) {
            return statusDiff;
        }

        var progressDiff = getDropProgressPercent(b) - getDropProgressPercent(a);
        if (progressDiff !== 0) {
            return progressDiff;
        }

        return getDropTimestamp(b) - getDropTimestamp(a);
    });

    return drops;
}

function getVisibleDropCategories() {
    return dropsState.orderedCategories.filter((category) => {
        return getFilteredDropsForCategory(category).length > 0;
    });
}

function changeDropsFilter(value) {
    dropsFilter = value;
    dropsPage = 1;
    safeStorage.setItem('dropsFilter', value);
    renderDropCategoryList();
    renderDropRows();
}

function changeDropsPage(offset) {
    dropsPage += offset;
    renderDropRows();
}

function normalizeDropsData(response) {
    var grouped = (response && response.categories && typeof response.categories === 'object')
        ? response.categories
        : {};

    var drops = (response && Array.isArray(response.drops)) ? response.drops : [];

    if (Object.keys(grouped).length === 0 && drops.length > 0) {
        grouped = {};
        drops.forEach((drop) => {
            var category = drop.category || 'Unknown';
            if (!grouped[category]) grouped[category] = [];
            grouped[category].push(drop);
        });
    }

    Object.keys(grouped).forEach((category) => {
        grouped[category] = grouped[category].slice().sort(compareDropsForTable);
    });

    var orderedCategories = Object.keys(grouped).sort((a, b) => {
        var aLatest = grouped[a][0] ? (grouped[a][0].x || 0) : 0;
        var bLatest = grouped[b][0] ? (grouped[b][0].x || 0) : 0;
        if (bLatest !== aLatest) {
            return bLatest - aLatest;
        }

        var aProgress = grouped[a][0] ? getDropProgressPercent(grouped[a][0]) : 0;
        var bProgress = grouped[b][0] ? getDropProgressPercent(grouped[b][0]) : 0;
        return bProgress - aProgress;
    });

    return {
        categories: grouped,
        orderedCategories: orderedCategories
    };
}

function findDropCategoryForNowWatching(entry) {
    if (!entry) return null;
    var visibleCategories = getVisibleDropCategories();

    // "Currently watching" reports the live stream's game (stream.game), while
    // drop categories are keyed by the drop campaign's game (campaign.game).
    // These are usually the same string, but come from two different Twitch
    // API objects fetched at different times, so they can diverge (most
    // commonly for wildcard/badge-sourced watches) - an exact match is tried
    // first, then a case-insensitive one, before falling back to matching by
    // streamer, which is reliable regardless of which "game" string diverged.
    if (entry.game) {
        if (visibleCategories.indexOf(entry.game) !== -1) {
            return entry.game;
        }
        var lowerGame = entry.game.toLowerCase();
        var caseInsensitiveMatch = visibleCategories.find((category) => category.toLowerCase() === lowerGame);
        if (caseInsensitiveMatch) return caseInsensitiveMatch;
    }

    if (entry.username) {
        var byStreamer = visibleCategories.find((category) => {
            return (dropsState.categories[category] || []).some((drop) => drop.streamer === entry.username);
        });
        if (byStreamer) return byStreamer;
    }

    return null;
}

function changeDropCategory(category) {
    currentDropCategory = category;
    dropsPage = 1;
    safeStorage.setItem('selectedDropCategory', category);
    renderDropCategoryList();
    renderDropRows();
}

function renderDropCategoryList() {
    var categoriesList = $('#drops-categories-list');
    categoriesList.empty();
    var visibleCategories = getVisibleDropCategories();

    if (visibleCategories.length === 0) {
        currentDropCategory = null;
        categoriesList.append('<li class="is-active"><a href="#">No categories yet</a></li>');
        return;
    }

    if (!currentDropCategory || visibleCategories.indexOf(currentDropCategory) === -1) {
        currentDropCategory = visibleCategories[0];
        dropsPage = 1;
    }

    visibleCategories.forEach((category) => {
        var isActive = currentDropCategory === category;
        var activeClass = isActive ? 'is-active' : '';
        var dropsCount = getFilteredDropsForCategory(category).length;
        var categoryLabel = `${category} (${dropsCount} ${dropsCount === 1 ? 'drop' : 'drops'})`;

        categoriesList.append(`
            <li class="${activeClass}">
                <a href="#" data-category="${escapeHtml(category)}">
                    ${escapeHtml(categoryLabel)}
                </a>
            </li>
        `);
    });

    $('#drops-categories-list a[data-category]').off('click').on('click', function (e) {
        e.preventDefault();
        changeDropCategory($(this).data('category'));
    });
}

function renderDropRows() {
    var dropsItems = $('#drops-items');
    var dropsCategoryTitle = $('#drops-category-title');
    dropsItems.empty();

    if (!currentDropCategory || !dropsState.categories[currentDropCategory]) {
        dropsCategoryTitle.text('');
        dropsItems.append('<div class="drops-empty">No drop events yet.</div>');
        $('#drops-pagination').hide();
        return;
    }

    var drops = getFilteredDropsForCategory(currentDropCategory);
    dropsCategoryTitle.text(`${currentDropCategory} (${drops.length})`);

    if (drops.length === 0) {
        dropsItems.append('<div class="drops-empty">No drops match this filter in this category.</div>');
        $('#drops-pagination').hide();
        return;
    }

    var totalPages = Math.max(1, Math.ceil(drops.length / dropsPerPage));
    if (dropsPage < 1) dropsPage = 1;
    if (dropsPage > totalPages) dropsPage = totalPages;

    var pageStart = (dropsPage - 1) * dropsPerPage;
    var pageDrops = drops.slice(pageStart, pageStart + dropsPerPage);

    $('#drops-page-info').text(`Page ${dropsPage} / ${totalPages}`);
    $('#drops-prev').prop('disabled', dropsPage <= 1);
    $('#drops-next').prop('disabled', dropsPage >= totalPages);
    $('#drops-pagination').toggle(totalPages > 1);

    pageDrops.forEach((drop) => {
        var timestamp = drop.datetime || '';
        var status = String(drop.status || '').toLowerCase();
        var currentMinutes = drop.current_minutes_watched || 0;
        var requiredMinutes = drop.minutes_required || 0;
        var displayedMinutes = Math.min(currentMinutes, requiredMinutes || currentMinutes);
        var progressPercent = Math.max(0, Math.min(100, drop.percentage_progress || 0));
        var progress = `${displayedMinutes}/${requiredMinutes} minutes (${progressPercent}%)`;
        var artUrl = drop.item_art_url || '';
        var itemName = drop.item_name || '';
        var campaign = drop.campaign || '';
        var streamer = drop.streamer || '';
        var dropEndAt = drop.drop_end_at || '';
        var endAtTimestamp = Date.parse(dropEndAt);
        var isExpired = !isNaN(endAtTimestamp) && Date.now() > endAtTimestamp;
        var isCompleted = requiredMinutes > 0 && currentMinutes >= requiredMinutes;
        var isFailed = drop.failed_to_achieve === true || (isExpired && !isCompleted && status !== 'captured');
        var statusClass = status === 'captured' ? 'is-captured' : 'is-progress';
        var expiresAtText = !isNaN(endAtTimestamp) ? new Date(endAtTimestamp).toLocaleString() : '';
        var progressBarClass = statusClass;
        var statusTooltip = '';
        var statusDisplay = status === 'captured'
            ? 'Captured'
            : status === 'in_progress'
                ? 'In Progress'
                : String(status || 'Unknown').replace(/_/g, ' ');

        if (isFailed) {
            statusDisplay = 'Expired';
            statusClass = 'is-failed';
            progressBarClass = 'is-failed';
            statusTooltip = 'Drop expired before completion';
        }

        var metadataSpans = [
            `<span>${escapeHtml(progress)}</span>`,
            campaign ? `<span>${escapeHtml(campaign)}</span>` : '',
            streamer ? `<span>${escapeHtml(streamer)}</span>` : '',
            expiresAtText ? `<span>Expires: ${escapeHtml(expiresAtText)}</span>` : '',
            timestamp ? `<span>${escapeHtml(timestamp)}</span>` : '',
        ].filter(Boolean).join('');

        var failedIcon = isFailed
            ? '<span class="drop-failed-icon">✕</span>'
            : '';
        var statusTitle = statusTooltip
            ? ` title="${escapeHtml(statusTooltip)}"`
            : '';

        var artHtml = artUrl
            ? `<img class="drop-art-thumb" src="${escapeHtml(artUrl)}" alt="${escapeHtml(itemName)} art">`
            : '<div class="drop-art-placeholder"><i class="fa fa-gift" aria-hidden="true"></i></div>';

        dropsItems.append(`
            <div class="drop-row">
                <div class="drop-row-art">${artHtml}</div>
                <div class="drop-row-body">
                    <div class="drop-row-top">
                        <div class="drop-item-name">${failedIcon}${escapeHtml(itemName || 'Unknown Drop')}</div>
                        <span class="drop-status ${statusClass}"${statusTitle}>${escapeHtml(statusDisplay)}</span>
                    </div>
                    <div class="drop-progress-block">
                        <div class="drop-progress-bar" aria-hidden="true">
                            <div class="drop-progress-fill ${progressBarClass}" style="width: ${progressPercent}%;"></div>
                        </div>
                        <div class="drop-progress-label">${escapeHtml(progress)}</div>
                    </div>
                    <div class="drop-row-meta">
                        ${metadataSpans}
                    </div>
                </div>
            </div>
        `);
    });
}

function renderDropsByCategory(response) {
    dropsState = normalizeDropsData(response);

    var savedDropCategory = safeStorage.getItem('selectedDropCategory');
    if (savedDropCategory && dropsState.categories[savedDropCategory]) {
        currentDropCategory = savedDropCategory;
    }

    if (!currentDropCategory || !dropsState.categories[currentDropCategory]) {
        currentDropCategory = dropsState.orderedCategories.length > 0
            ? dropsState.orderedCategories[0]
            : null;
    }

    renderDropCategoryList();
    renderDropRows();
}

function escapeHtml(text) {
    return String(text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

// Draws config.py's value in the field with show(field), unless the user
// changed the field since it was last drawn.
function showConfigValue(selector, show) {
    var field = $(selector);
    configEdits.show(editKeyOf(field[0]), function () { show(field); });
}

// The [data-edit-key] fields inside container (elementFields() in
// config_edits.js).
function configFields(container) {
    return elementFields($(container).find('[data-edit-key]').get());
}

// Takes container's rows out and draws them again with build(edited), where
// edited holds the user's own elements for the fields they changed, by key
// (rebuildRows() in config_edits.js). Those elements go back into the rebuilt
// rows, keeping what the user entered; a field that can't be changed any more
// shows what config.py holds instead. The old rows are detached rather than
// emptied, so the user's elements keep their data and handlers, and if
// build() throws they are put back as they were (and whatever build() drew
// is dropped). Every Config tab list is redrawn this way, so a list whose
// redraw throws keeps showing its old rows; renderWebConfig() then marks it
// stale (drawConfigList()).
function rebuildConfigRows(container, build) {
    rebuildRows(configEdits, {
        fields: function () {
            return configFields(container);
        },
        detach: function () {
            return container.children().detach();
        },
        putBack: function (old) {
            container.empty().append(old);
        },
        discard: function (old) {
            old.remove();
        }
    }, build);
}

// Draws a Config tab list with render(). If render() throws, the list keeps
// the rows it showed, which may no longer match config.py, so it is marked
// stale until a redraw works. sortable() returns the list's Sortable, or
// null if it has none (or creating it was what threw).
function drawConfigList(container, sortable, render) {
    try {
        render();
    } catch (error) {
        markConfigListStale(container, true, sortable());
        throw error;
    }
    markConfigListStale(container, false, sortable());
}

// Marks container's rows as stale (or current again): a note before the list
// says so, and its rows can't be removed or dragged. Their fields stay
// editable, so the user's unsaved edits aren't lost, and so do the buttons
// that edit or save a row (a streamer's Configure, a notification's Save):
// config.py refuses a save for a row it no longer has. The note is a sibling, not a
// row, so it isn't redrawn, dragged or read as one. A list drawn again has
// new rows, whose Remove buttons are enabled.
function markConfigListStale(container, stale, sortable) {
    container.toggleClass('config-list-stale', stale);
    var note = container.prev('.config-stale-note');
    if (stale) {
        if (!note.length) {
            container.before($('<p>')
                .addClass('config-help config-stale-note')
                .attr('role', 'status')
                .text('This list could not be redrawn and may be out of date. Reload the page to see the current settings.'));
        }
        container.find('.remove-streamer, .remove-category').prop('disabled', true);
    } else {
        note.remove();
    }
    if (sortable) sortable.option('disabled', stale);
}

// True when button is disabled or in a list marked stale, so its click must
// not act on its row (a click can still reach a disabled button's handler
// if the page is changed by hand).
function configRowLocked(button) {
    return button.disabled === true || $(button).closest('.config-list-stale').length > 0;
}

// Runs rebuild(), which redraws container, and then gives the focus back to
// the field that had it (or the field with its key in the rebuilt rows).
function keepConfigFocus(container, rebuild) {
    var focused = document.activeElement;
    var inside = Boolean(focused && container[0] && $.contains(container[0], focused));
    var key = inside ? editKeyOf(focused) : '';
    var selection = null;
    if (inside) {
        try {
            selection = [focused.selectionStart, focused.selectionEnd];
        } catch (error) {
            selection = null;
        }
    }
    // Also when rebuild() throws: the old rows are back then.
    try {
        rebuild();
    } finally {
        if (inside && document.activeElement !== focused) {
            refocusConfigField(container, focused, key, selection);
        }
    }
}

function refocusConfigField(container, focused, key, selection) {
    var target = document.body.contains(focused)
        ? focused
        : (key ? container.find('[data-edit-key]').filter(function () {
            return editKeyOf(this) === key;
        })[0] : null);
    if (!target) return;
    target.focus();
    if (target === focused && selection && selection[0] !== null) {
        try {
            target.setSelectionRange(selection[0], selection[1]);
        } catch (error) {
            // Not a text box (a number box, say): the caret stays where focus() put it.
        }
    }
}

// The rows of container that are open (<details open>), by their attribute
// name, to open again once it is rebuilt.
function openConfigRows(container, name) {
    return container.children('[open]').map(function () {
        return String($(this).attr(name)).toLowerCase();
    }).get();
}

function reopenConfigRows(container, name, open) {
    container.children().each(function () {
        if (open.indexOf(String($(this).attr(name)).toLowerCase()) !== -1) {
            $(this).prop('open', true);
        }
    });
}

// Redraws the Config tab from config, the settings as config.py holds them.
// Fields the user changed since they were last drawn keep what they entered.
// Each section is drawn on its own: one that throws keeps what it showed
// (the lists' rows are rebuilt with rebuildConfigRows(), which puts the old
// rows back, and such a list is marked stale until it is drawn again), the
// others are still drawn from config, and the first error is thrown once they
// all are.
function renderWebConfig(config) {
    webConfigState = config;
    var failed = false;
    var firstError;
    function draw(section) {
        try {
            section();
        } catch (error) {
            if (!failed) {
                failed = true;
                firstError = error;
            }
        }
    }
    draw(function () {
        var container = $('#configured-streamers');
        drawConfigList(container, function () { return configuredStreamersSortable; }, function () {
            keepConfigFocus(container, function () {
                renderConfiguredStreamers(config.streamers || []);
            });
        });
    });
    draw(function () {
        drawConfigList($('#configured-categories'), function () { return configuredCategoriesSortable; }, function () {
            renderConfiguredCategories(config.categories || []);
        });
    });
    draw(function () {
        showConfigValue('#category-limit', function (field) { field.val(config.category.limit); });
        showConfigValue('#category-sort', function (field) { field.val(config.category.sort); });
        showConfigValue('#category-refresh', function (field) { field.val(config.category.refresh_interval_hours); });
        showConfigValue('#category-drops-enabled', function (field) { field.prop('checked', config.category.drops_enabled); });
    });
    draw(function () {
        var container = $('#source-settings-list');
        drawConfigList(container, function () { return sourceSettingsSortable; }, function () {
            keepConfigFocus(container, function () {
                renderSourceSettings(config, config.source_order || []);
            });
        });
    });
    draw(function () {
        if (config.sources_editable === false) {
            // Read-only: it shows what config.py holds.
            configEdits.forget('category-drops-override-streamers');
        }
        showConfigValue('#category-drops-override-streamers', function (field) {
            field.prop('checked', config.category_drops_override_streamers === true);
        });
    });
    draw(function () {
        if (config.sources_editable === false || config.wildcard_quests_editable === false) {
            // Read-only: it shows what config.py holds.
            configEdits.forget('wildcard-quests');
        }
        showConfigValue('#wildcard-quests', function (field) {
            field.prop('checked', config.wildcard_quests === true);
        });
    });
    draw(function () {
        showConfigValue('#console-log-level', function (field) { field.val(config.logging.console_level); });
        showConfigValue('#file-log-level', function (field) { field.val(config.logging.file_level); });
        showConfigValue('#daily-report-enabled', function (field) { field.prop('checked', config.logging.daily_report); });
        showConfigValue('#daily-report-time', function (field) { field.val(config.logging.daily_report_time); });
    });
    draw(function () {
        showConfigValue('#update-check-enabled', function (field) { field.prop('checked', config.updates.enabled); });
        showConfigValue('#update-check-interval', function (field) { field.val(config.updates.interval_hours); });
        showConfigValue('#update-check-startup-only', function (field) { field.prop('checked', config.updates.startup_only); });
    });
    draw(function () {
        showConfigValue('#android-login-enabled', function (field) {
            field.prop('checked', Boolean(config.login && config.login.android));
        });
    });
    draw(function () {
        renderHistorySettings(config.history);
    });
    draw(toggleUpdateInterval);
    draw(function () {
        var container = $('#notification-settings');
        drawConfigList(container, function () { return null; }, function () {
            keepConfigFocus(container, function () {
                renderNotificationSettings(config);
            });
        });
    });
    // Edits of fields no longer on the tab (a removed streamer's) are dropped.
    // A section that failed shows its old fields, so their edits stay.
    draw(function () {
        configEdits.keep($('#config-panel').find('[data-edit-key], input[id], select[id]').map(function () {
            return editKeyOf(this);
        }).get());
    });
    if (failed) throw firstError;
}

// The names of config.py's streamers or categories, as the latest reply
// holds them.
function configuredNames(list) {
    var items = (webConfigState && webConfigState[list]) || [];
    return items.map(function (item) {
        return list === 'streamers' ? item.username : item;
    });
}

var configuredStreamersSortable = null;
var configuredCategoriesSortable = null;
var sourceSettingsSortable = null;

// Creates a Sortable instance once per container (re-rendering only
// replaces the container's children, not the container element itself, so
// re-running Sortable.create on every render would stack duplicate
// instances on the same DOM node).
function makeSortable(containerEl, onEnd) {
    return Sortable.create(containerEl, {
        handle: '.drag-handle',
        ghostClass: 'sortable-ghost',
        onEnd: function (evt) {
            // A stale list's drag is disabled (markConfigListStale()); one
            // that ends anyway doesn't save its rows' order.
            if ($(containerEl).hasClass('config-list-stale')) return;
            // Dropping a row back where it started still fires onEnd; skip
            // the save so a no-op drag doesn't rewrite config.py or pop a
            // "order was updated" toast.
            if (onEnd && evt.oldIndex !== evt.newIndex) {
                onEnd(evt);
            }
        }
    });
}

function renderConfiguredStreamers(streamers) {
    var container = $('#configured-streamers');
    streamers = pendingOrders.arrange('streamers', streamers, function (streamer) {
        return streamer.username;
    });
    rebuildConfigRows(container, function () {
        buildConfiguredStreamers(container, streamers);
    });
    $('.configure-streamer').off('click').on('click', function () {
        if (this.disabled) return;
        openStreamerSettings($(this).closest('.config-streamer'), this);
    });
    $('.remove-streamer').off('click').on('click', function () {
        if (configRowLocked(this)) return;
        var username = $(this).closest('.config-streamer').attr('data-username');
        showConfirmDialog({
            title: 'Remove streamer?',
            message: `Remove ${username} from the miner configuration?`,
            confirmLabel: 'Remove',
            onConfirm: function () {
                updateWebConfig({ action: 'remove', kind: 'streamers', value: username }, `${username} was removed.`);
            }
        });
    });
}

// Draws the streamers' rows into the emptied container. Each row's settings
// are edited in the Configure dialog (openStreamerSettings()).
function buildConfiguredStreamers(container, streamers) {
    if (!configuredStreamersSortable) {
        configuredStreamersSortable = makeSortable(container[0], function () {
            var reordered = $('#configured-streamers .config-streamer').map(function () {
                return $(this).attr('data-username');
            }).get();
            var token = pendingOrders.start('streamers', reordered);
            // Built when it is sent: the streamers config.py holds then (an
            // add or remove before it may have changed them), in this order.
            updateWebConfig(function () {
                return {
                    action: 'reorder_streamers',
                    usernames: pendingOrders.arrange('streamers', configuredNames('streamers'))
                };
            }, 'Streamer order was updated.').then(function () {
                pendingOrders.finish('streamers', token);
            });
        });
    }
    if (!streamers.length) {
        container.append($('<span>').addClass('config-empty').text('No streamers configured.'));
        return;
    }
    var duplicate = duplicateStreamerKey(streamers.map(function (streamer) {
        return streamer.username;
    }));
    streamers.forEach(function (streamer, index) {
        var item = $('<div>').addClass('config-item config-streamer')
            .attr('data-username', streamer.username)
            // The settings this row's dialog opens with: this reply's.
            .data('streamer-settings', streamer.settings || {})
            .data('streamer-access', {
                unknown: streamer.unknown || [],
                locked: streamer.locked || [],
                inherited: streamer.inherited || []
            });
        item.append($('<span>').addClass('drag-handle icon is-small').attr('aria-hidden', 'true').html('<i class="fas fa-grip-vertical"></i>'));
        item.append($('<strong>').addClass('config-item-name').text(streamer.username));
        var actions = $('<div>').addClass('config-item-actions');
        var configure = $('<button>')
            .addClass('button is-small is-link configure-streamer')
            .attr({ type: 'button', 'aria-haspopup': 'dialog', 'aria-label': `Configure ${streamer.username}` })
            .append($('<span>').addClass('icon is-small').html('<i class="fas fa-cog" aria-hidden="true"></i>'))
            .append($('<span>').text('Configure'));
        actions.append(configure);
        if (duplicate !== null) {
            // While any username is listed more than once, the server
            // refuses every streamer's settings, so a dialog would only lose
            // what is typed.
            var note = duplicateStreamerMessage(duplicate);
            var noteId = `configure-streamer-note-${index}`;
            configure.prop('disabled', true).attr({ title: note, 'aria-describedby': noteId });
            actions.append($('<span>').attr({ id: noteId, hidden: 'hidden' }).text(note));
        }
        actions.append($('<button>').addClass('button is-small is-danger remove-streamer').attr('type', 'button').text('Remove'));
        item.append(actions);
        container.append(item);
    });
}

// How the server and the miner compare usernames (_username_key).
function streamerKey(username) {
    return String(username).trim().toLowerCase();
}

// The first username listed more than once in usernames, as streamerKey()
// gives it (the server names it the same way), or null. A Map, so a name
// like __proto__ or constructor is counted like any other.
function duplicateStreamerKey(usernames) {
    var seen = new Map();
    var keys = usernames.map(streamerKey);
    for (var index = 0; index < keys.length; index += 1) {
        seen.set(keys[index], (seen.get(keys[index]) || 0) + 1);
    }
    for (var at = 0; at < keys.length; at += 1) {
        if (seen.get(keys[at]) > 1) return keys[at];
    }
    return null;
}

// Why no streamer can be configured while username is listed more than
// once, as the server says when it refuses the save.
function duplicateStreamerMessage(username) {
    return `${username} is listed more than once in STREAMERS in config.py. Remove the extra entry in config.py before configuring any streamer's settings.`;
}

// The rows are rebuilt with rebuildConfigRows(): if drawing them throws, the
// rows shown before are put back, and renderWebConfig() marks them stale, with
// their Remove buttons disabled, until they are drawn again.
function renderConfiguredCategories(categories) {
    categories = pendingOrders.arrange('categories', categories);
    var container = $('#configured-categories');
    rebuildConfigRows(container, function () {
        buildConfiguredCategories(container, categories);
    });
}

// Draws the categories' rows into the emptied container and wires their
// Remove buttons. Only the new rows' buttons are wired: if drawing them
// throws, the old rows are put back with theirs, which are disabled while
// the list is stale (markConfigListStale()).
function buildConfiguredCategories(container, categories) {
    if (!configuredCategoriesSortable) {
        configuredCategoriesSortable = makeSortable(container[0], function () {
            var reordered = $('#configured-categories .config-item-name').map(function () {
                return $(this).text();
            }).get();
            var token = pendingOrders.start('categories', reordered);
            // Built when it is sent, like the streamers' reorder.
            updateWebConfig(function () {
                return {
                    action: 'reorder_categories',
                    categories: pendingOrders.arrange('categories', configuredNames('categories'))
                };
            }, 'Category order was updated.').then(function () {
                pendingOrders.finish('categories', token);
            });
        });
    }
    if (!categories.length) {
        container.append($('<span>').addClass('config-empty').text('No categories configured.'));
        return;
    }
    categories.forEach(function (category) {
        var row = $('<div>').addClass('config-item config-category');
        row.append($('<span>').addClass('drag-handle icon is-small').attr('aria-hidden', 'true').html('<i class="fas fa-grip-vertical"></i>'));
        row.append($('<span>').addClass('config-item-name').text(category));
        var actions = $('<div>').addClass('config-item-actions');
        actions.append($('<button>').addClass('button is-small is-danger remove-category').attr('type', 'button').text('Remove'));
        row.append(actions);
        container.append(row);
    });
    container.find('.remove-category').on('click', function () {
        if (configRowLocked(this)) return;
        var category = $(this).closest('.config-category').find('.config-item-name').text();
        showConfirmDialog({
            title: 'Remove category?',
            message: `Remove ${category} from the miner configuration?`,
            confirmLabel: 'Remove',
            onConfirm: function () {
                updateWebConfig({ action: 'remove', kind: 'categories', value: category }, `${category} was removed.`);
            }
        });
    });
}

var SOURCE_LABELS = {
    streamers: 'Explicit streamers',
    followers: 'Followed channels',
    categories: 'Categories',
    badges: 'Badge campaigns',
    wildcard_categories: 'Wildcard categories'
};

function renderSourceSettings(config, sourceOrder) {
    var editable = config.sources_editable !== false;
    var container = $('#source-settings-list').attr('data-edit-key', 'source-order');
    var shownOrder = container.children('.config-source').map(function () {
        return $(this).attr('data-source-row');
    }).get();
    $('#source-settings-note').prop('hidden', editable);
    // A save would write the switches' values over settings they can't show.
    $('#source-settings-form button[type="submit"]').prop('disabled', !editable);
    $('#category-drops-override-streamers').prop('disabled', !editable);
    // Its own check too: config.py may set it where the dashboard can't
    // change it while the other switches still save.
    $('#wildcard-quests').prop('disabled', !editable || config.wildcard_quests_editable === false);
    if (!sourceSettingsSortable) {
        sourceSettingsSortable = makeSortable(container[0], function () {
            configEdits.mark('source-order');
        });
    }
    var order = sourceOrder.length ? sourceOrder : Object.keys(SOURCE_LABELS);
    if (!editable) {
        // Read-only: it shows what config.py holds.
        configEdits.forget('source-order');
    } else if (configEdits.isEdited('source-order')) {
        order = mergeEditedOrder(shownOrder, order);
    }
    rebuildConfigRows(container, function () {
        order.forEach(function (source) {
            var row = $('<div>').addClass('config-item config-source').attr('data-source-row', source);
            row.append($('<span>').addClass('drag-handle icon is-small').attr('aria-hidden', 'true').html('<i class="fas fa-grip-vertical"></i>'));
            var label = $('<label>').addClass('checkbox').text(` ${SOURCE_LABELS[source] || source}`);
            var state = sourceSwitchState(source, config);
            var input = $('<input>').attr({ type: 'checkbox', 'data-source': source, 'data-edit-key': `source:${source}` })
                .prop('checked', state.checked).prop('disabled', state.disabled);
            if (state.title) label.attr('title', state.title);
            label.prepend(input);
            row.append(label);
            container.append(row);
        });
    });
}

// Renders save/error feedback as a stack of temporary toasts (top-right,
// position: fixed) instead of a single notification the user has to scroll
// down to see. Multiple toasts can be visible at once; each manages its own
// dismiss timer/animation independently. Returns a function that dismisses
// the toast (calling it again does nothing).
function showConfigMessage(message, isError) {
    var toast = $('<div>')
        .addClass('toast notification')
        .toggleClass('is-danger', isError)
        .toggleClass('is-success', !isError)
        .attr('role', isError ? 'alert' : 'status');
    toast.append($('<span>').addClass('toast-message').text(message));
    var closeButton = $('<button>')
        .addClass('toast-close')
        .attr({ type: 'button', 'aria-label': 'Dismiss notification' })
        .html('&times;');
    toast.append(closeButton);

    var dismissed = false;
    function dismiss() {
        if (dismissed) return;
        dismissed = true;
        toast.removeClass('toast-visible');
        setTimeout(function () { toast.remove(); }, 200);
    }
    closeButton.on('click', dismiss);

    $('#toast-container').append(toast);
    requestAnimationFrame(function () {
        toast.addClass('toast-visible');
    });

    // Success toasts clear themselves; errors stay until dismissed so a
    // problem the user needs to act on can't silently disappear unread.
    if (!isError) {
        setTimeout(dismiss, 5000);
    }
    return dismiss;
}

// A /config request worked, but its reply couldn't be drawn (a bug in a row's
// drawing, say): the section that failed keeps what it showed before (a list
// is marked stale, with a note of its own), and the other sections are still
// drawn from the reply.
function reportConfigRenderError(result) {
    if (!result.renderError) return;
    console.error('The Config tab could not be redrawn:', result.renderError);
    showConfigMessage('The Config tab could not be fully redrawn. Reload the page to see the current settings.', true);
}

// A /config request that got no answer (configOutcomeUnknown()): the server
// may still have applied it, so the tab is reloaded from config.py instead of
// inviting a retry that would apply it twice.
// (configRequests reloads the tab after any failed action.) Returns the
// toast's dismiss function (showConfigMessage()).
function reportConfigOutcomeUnknown() {
    return showConfigMessage('The miner did not answer, so the change may or may not have been saved. Reloading the configuration: check it before trying again.', true);
}

// The "may or may not have been saved" toast (reportConfigOutcomeUnknown())
// of one save, and only that one. The save's result and the report of the
// reload after it may come in either order. Once that reload says what
// became of the save (configWriteOutcomeMessage()), its own toast says so:
// this one is then dismissed, or never shown. It stays when the miner
// couldn't tell, or the reload failed.
function createLostConfigSaveNotice() {
    var dismiss = null;
    var known = false;
    return {
        // The save got no answer.
        lost: function () {
            if (!known && !dismiss) dismiss = reportConfigOutcomeUnknown();
        },
        // The reload after the save was reported (reportConfigLoad()).
        reloaded: function (reload) {
            if (!reload || !reload.ok || !configWriteOutcomeMessage(reload.request)) return;
            known = true;
            if (dismiss) dismiss();
        }
    };
}

function loadWebConfig() {
    return configRequests.load().then(reportConfigLoad);
}

// Reports how a reload of the tab from config.py went, and the outcome of
// the save it was made after when the miner reported one (result.request).
// With options.quiet, the caller reports what the reload learned of that
// save itself: neither its outcome nor a failure to reload is shown.
function reportConfigLoad(result, options) {
    var quiet = Boolean(options && options.quiet);
    if (result.ok) {
        configLoaded = true;
        if (result.request) reportConfigWriteOutcome(result.request, quiet);
        reportConfigRenderError(result);
        return;
    }
    if (quiet) return;
    var xhr = result.error;
    showConfigMessage(xhr && xhr.responseJSON && xhr.responseJSON.error
        ? xhr.responseJSON.error : 'Unable to load configuration.', true);
}

// What became of a save that got no answer, as the reload after it reported
// it: { text, isError }, or null when the miner couldn't tell (it may have
// restarted since), and the "may or may not have been saved" message stands.
function configWriteOutcomeMessage(outcome) {
    if (!outcome) return null;
    if (outcome.status === 'applied') {
        return { text: 'The miner\'s answer was lost, but the change was saved after all.', isError: false };
    }
    if (outcome.status === 'cancelled') {
        return { text: 'The miner did not receive the change in time, so it was not saved. You can try again.', isError: true };
    }
    if (outcome.status === 'refused' || outcome.status === 'failed') {
        return { text: outcome.error || 'The change was not saved.', isError: true };
    }
    return null;
}

// Reports the outcome of a save that got no answer. An applied one counts
// as a save that succeeded (configRequests already treated its fields as
// saved).
function reportConfigWriteOutcome(outcome, quiet) {
    if (outcome.status === 'applied') window.dispatchEvent(new CustomEvent('web-config-updated'));
    if (quiet) return;
    var message = configWriteOutcomeMessage(outcome);
    if (message) showConfigMessage(message.text, message.isError);
}

function addWebConfigValue(kind, input) {
    var value = input.val().trim();
    if (!value) return;
    var button = input.closest('form').find('button').prop('disabled', true);
    var notice = createLostConfigSaveNotice();
    var saveOptions = {
        reloaded: function (reload) {
            reportConfigLoad(reload);
            notice.reloaded(reload);
        }
    };
    configRequests.save({ action: 'add', kind: kind, value: value }, [], saveOptions).then(function (result) {
        button.prop('disabled', false);
        if (!result.ok) {
            var xhr = result.error;
            if (configOutcomeUnknown(xhr)) {
                notice.lost();
                return;
            }
            showConfigMessage(xhr && xhr.responseJSON && xhr.responseJSON.error
                ? xhr.responseJSON.error : 'Unable to update configuration.', true);
            return;
        }
        window.dispatchEvent(new CustomEvent('web-config-updated'));
        input.val('');
        showConfigMessage(`${value} was added. The miner will reload it shortly.`, false);
        reportConfigRenderError(result);
    });
}

// Saves one Config tab action. payload is the action, or a function that
// builds it when it is sent (createConfigRequests()). section is the form or
// row whose enabled fields the save sends: once it succeeds, they show what config.py now holds, while the
// other sections keep the user's unsaved edits. Resolves with the request's
// result (createConfigRequests()) once it has been reported. When a save
// got no answer, its "may or may not have been saved" toast goes once the
// reload after it says what became of it (createLostConfigSaveNotice()).
// With options.quietErrors, a failure (refused or unanswered), and what the
// reload after an unanswered one learns of it (including that the reload
// failed), aren't reported: the caller shows them itself, from
// options.reloaded(result), which gets that reload's result. A reload that
// fails after a refused save is still reported, as the caller doesn't.
function updateWebConfig(payload, successMessage, button, section, options) {
    var quiet = Boolean(options && options.quietErrors);
    var notice = createLostConfigSaveNotice();
    if (button) button.prop('disabled', true);
    // A disabled field isn't sent (the update interval while startup-only is
    // on), so its edit stays.
    var keys = section ? $(section).find('[data-edit-key], input[id], select[id]').filter(function () {
        return !this.disabled;
    }).map(function () {
        return editKeyOf(this);
    }).get() : [];
    var saveOptions = {
        // error is the save's own: it tells whether the save got no answer,
        // whether or not its result has come yet.
        reloaded: function (reload, error) {
            // The caller hears of it even if reporting it fails: the
            // Configure dialog stays busy until it does.
            try {
                reportConfigLoad(reload, { quiet: quiet && configOutcomeUnknown(error) });
                if (!quiet) notice.reloaded(reload);
            } finally {
                if (options && options.reloaded) options.reloaded(reload);
            }
        }
    };
    return configRequests.save(payload, keys, saveOptions).then(function (result) {
        if (button) button.prop('disabled', false);
        if (result.ok) {
            window.dispatchEvent(new CustomEvent('web-config-updated'));
            showConfigMessage(successMessage, false);
            reportConfigRenderError(result);
            return result;
        }
        var xhr = result.error;
        if (quiet) return result;
        if (configOutcomeUnknown(xhr)) {
            notice.lost();
            return result;
        }
        // configRequests reloads the tab before the next request: the DOM
        // may show a change that wasn't saved (SortableJS moves a row before
        // onEnd fires). Edited fields, including the ones this save sent,
        // keep what the user entered.
        showConfigMessage(xhr && xhr.responseJSON && xhr.responseJSON.error
            ? xhr.responseJSON.error : 'Unable to update configuration.', true);
        return result;
    });
}

// The Configure dialog of a configured streamer (#streamer-settings-modal).
// Its fields' names and how their values become settings are in
// assets/streamer_settings.js. null while it is closed.
var streamerSettingsDialog = null;

// Fills the dialog's lists with the choices streamer_settings.js knows.
function setupStreamerSettingsDialog() {
    var form = $('#streamer-settings-form');
    [
        ['chat', STREAMER_CHAT_PRESENCES],
        ['bet_strategy', BET_STRATEGIES],
        ['bet_stealth_mode', BET_STEALTH_MODES],
        ['bet_delay_mode', BET_DELAY_MODES],
        ['filter_by', BET_FILTER_KEYS],
        ['filter_where', BET_FILTER_CONDITIONS]
    ].forEach(function (list) {
        var select = form.find(`select[name="${list[0]}"]`).empty();
        list[1].forEach(function (option) {
            select.append($('<option>').val(option[0]).text(option[1]));
        });
    });
    // The hints the page gives, for fields that don't show an unknown value.
    form.find('input[name]').each(function () {
        $(this).data('placeholder', $(this).attr('placeholder') || '');
    });
    $('#streamer-settings-close').on('click', cancelStreamerSettings);
    $('#streamer-settings-cancel').on('click', cancelStreamerSettings);
    form.on('submit', saveStreamerSettingsDialog);
    form.on('change', 'input, select', showStreamerSettingsControls);
    // No click handler on the backdrop and none for Escape: the dialog
    // closes only through its Close buttons, which ask before discarding
    // changes, or a save.
    $('#streamer-settings-modal').on('keydown', keepStreamerSettingsFocus);
}

// The Streamers list's rows for username, in order, its case and spaces
// aside as the server matches it.
function streamerRows(username) {
    return $('#configured-streamers .config-streamer').filter(function () {
        return streamerKey($(this).attr('data-username')) === streamerKey(username);
    });
}

// duplicateStreamerKey() of the usernames the Streamers list shows now.
function shownDuplicateStreamer() {
    return duplicateStreamerKey($('#configured-streamers .config-streamer').map(function () {
        return $(this).attr('data-username');
    }).get());
}

// What the dialog may change for the streamer of row and what the global
// defaults allow, as the tab shows them now.
function streamerSettingsAccess(row) {
    var defaults = (webConfigState && webConfigState.streamer_defaults) || {};
    var defaultsUnknown = (webConfigState && webConfigState.streamer_defaults_unknown) || [];
    var access = row.data('streamer-access') || {};
    // A global filter is on for every streamer; one config.py sets in a
    // way the dashboard can't read may be.
    var filterLocked = streamerFilterLocked(defaults);
    var lockedFields = streamerSettingsFieldsOf(access.locked);
    // What each field the dialog can hand back to the global defaults gets
    // from them: { text } with null text when the dashboard can't read it.
    var inheritable = {};
    STREAMER_SETTING_FORM.forEach(function (setting) {
        if (!setting.inherit) return;
        inheritable[(setting.own || setting.fields)[0]] = {
            text: streamerInheritedText(setting, defaults, defaultsUnknown)
        };
    });
    return {
        context: { unknown: access.unknown || [], defaults: defaults, defaultsUnknown: defaultsUnknown },
        unknownFields: streamerSettingsFieldsOf(access.unknown),
        inheritedFields: streamerSettingsFieldsOf(access.inherited),
        lockedFields: lockedFields,
        allLocked: streamerSettingsFields().get().every(function (node) {
            return lockedFields.indexOf($(node).attr('name')) !== -1;
        }),
        filterLocked: filterLocked,
        filterMaybeLocked: !filterLocked && streamerFilterLocked(defaults, defaultsUnknown),
        pointsLimit: streamerInheritedPointsLimit(defaults, defaultsUnknown),
        inheritable: inheritable
    };
}

// Opens the dialog for the streamer of row, a .config-streamer, with the
// settings that row was drawn with. opener gets the focus back on close.
function openStreamerSettings(row, opener) {
    // One at a time: the page behind an open dialog is inert anyway.
    if (streamerSettingsDialog) return;
    // The Restart button is disabled while a restart is pending, and the
    // page reloads when the miner is back, which would drop the dialog.
    if ($('#restart-miner').prop('disabled') === true) {
        showConfigMessage('The miner is restarting. Configure the streamer once this page reloads.', true);
        return;
    }
    var username = row.attr('data-username');
    // Every Configure button is disabled then (buildConfiguredStreamers()).
    if (shownDuplicateStreamer() !== null) return;
    var access = row.data('streamer-access') || {};
    var values = streamerSettingsFormValues(row.data('streamer-settings'), access.unknown, access.inherited);
    streamerSettingsDialog = Object.assign(streamerSettingsAccess(row), {
        username: username,
        initial: values,
        // The unknown settings initial was read with: a reload behind the
        // dialog doesn't change what its fields started from.
        initialUnknown: access.unknown || [],
        opener: opener,
        saving: false,
        inert: []
    });
    $('#streamer-settings-username').text(username);
    writeStreamerSettingsForm(values);
    // A global filter is on for every streamer. Set here, not when the
    // controls are redrawn, so a redraw never changes what a field holds.
    if (streamerSettingsDialog.filterLocked) {
        $('#streamer-settings-form').find('[name="filter_enabled"]').prop('checked', true).prop('indeterminate', false);
    }
    showStreamerSettingsError(null);
    showStreamerSettingsBusy(false);
    showStreamerSettingsControls();
    // What the fields hold now: a box drops what it can't show (a line
    // break in a text box, say), and that isn't a change the user made.
    streamerSettingsDialog.initial = readStreamerSettingsForm();
    var modal = $('#streamer-settings-modal').addClass('is-active').attr('aria-hidden', 'false');
    // The page behind takes no clicks, focus or keys until the dialog
    // closes; the toasts stay readable and announced.
    streamerSettingsDialog.inert = $(document.body).children().filter(function () {
        return this !== modal[0] && this.id !== 'toast-container' && !this.inert;
    }).get();
    streamerSettingsDialog.inert.forEach(function (node) { node.inert = true; });
    // The toasts stay readable, but their buttons are hidden (style.css).
    $(document.body).addClass('streamer-settings-open');
    var first = streamerSettingsFields().filter(function () { return !this.disabled; }).first();
    // Read-only, it can only be closed.
    (first.length ? first : $('#streamer-settings-cancel')).focus();
}

// The Close buttons: closes the dialog, once the user agrees to discard
// what they changed in it, if anything.
function cancelStreamerSettings() {
    var dialog = streamerSettingsDialog;
    if (!dialog || dialog.saving) return;
    // Already asking: the dialog is inert behind the question.
    if ($('#confirm-modal').hasClass('is-active')) return;
    var values = readStreamerSettingsForm();
    var changed = Object.keys(values).some(function (name) {
        return values[name] !== dialog.initial[name];
    });
    if (!changed) {
        closeStreamerSettings();
        return;
    }
    // The Close button used gets the focus back if the user keeps editing.
    var closer = this;
    showConfirmDialog({
        title: 'Discard changes?',
        message: `Discard your unsaved changes to ${dialog.username}'s settings?`,
        confirmLabel: 'Discard',
        over: '#streamer-settings-modal',
        onConfirm: function () {
            // Only the dialog the question was about.
            if (streamerSettingsDialog === dialog) closeStreamerSettings();
        },
        onCancel: function () {
            if (streamerSettingsDialog !== dialog) return;
            var back = $(closer).is('#streamer-settings-close, #streamer-settings-cancel') && !closer.disabled
                ? $(closer) : $('#streamer-settings-cancel');
            back.focus();
        }
    });
}

// Closes the dialog without asking: after a save, or once the user agreed.
function closeStreamerSettings() {
    if (!streamerSettingsDialog || streamerSettingsDialog.saving) return;
    // A question still shown over the dialog goes with it, first, so the
    // inert state it put back is the one the dialog then undoes.
    if (confirmDialogLayer && confirmDialogLayer.below === $('#streamer-settings-modal')[0]) closeConfirmDialog();
    var opener = streamerSettingsDialog.opener;
    var username = streamerSettingsDialog.username;
    streamerSettingsDialog.inert.forEach(function (node) { node.inert = false; });
    $(document.body).removeClass('streamer-settings-open');
    streamerSettingsDialog = null;
    $('#streamer-settings-modal').removeClass('is-active').attr('aria-hidden', 'true');
    showStreamerSettingsError(null);
    if (!opener || !document.body.contains(opener) || opener.disabled) {
        // A save redraws the rows: focus the streamer's new button, unless
        // it is disabled (a username listed twice since).
        opener = streamerRows(username).find('.configure-streamer').filter(function () {
            return !this.disabled;
        })[0];
    }
    if (opener) opener.focus();
}

function streamerSettingsFields() {
    return $('#streamer-settings-form').find('input[name], select[name]');
}

// A field showing a value config.py sets in a way the dashboard can't
// read: an indeterminate checkbox, an empty box saying so, or a list on its
// Unknown choice.
var STREAMER_SETTING_UNKNOWN = 'Unknown: set in config.py';

// A bet field the streamer takes from the global defaults: an empty box
// with this hint, or a list on this choice (STREAMER_SETTING_INHERIT).
function streamerInheritedLabel(text, box) {
    if (text === null) return box ? 'Global default: unknown, set in config.py' : 'Global default (unknown: set in config.py)';
    return box ? `Global default: ${text}` : `Global default (${text})`;
}

function writeStreamerSettingsForm(values) {
    var dialog = streamerSettingsDialog;
    streamerSettingsFields().each(function () {
        var field = $(this);
        var name = field.attr('name');
        if (!Object.prototype.hasOwnProperty.call(values, name)) return;
        var inheritable = dialog.inheritable[name];
        // Inherited, a field shows that even when the global value is unknown.
        var unknown = dialog.unknownFields.indexOf(name) !== -1
            && dialog.inheritedFields.indexOf(name) === -1;
        if (field.attr('type') === 'checkbox') {
            field.prop('checked', values[name] === true).prop('indeterminate', values[name] === null);
            return;
        }
        if (field.is('select')) {
            field.find('option[value=""]').remove();
            field.find(`option[value="${STREAMER_SETTING_INHERIT}"]`).remove();
            if (inheritable) {
                field.prepend($('<option>').val(STREAMER_SETTING_INHERIT).text(streamerInheritedLabel(inheritable.text, false)));
            }
            if (unknown) field.prepend($('<option>').val('').text(STREAMER_SETTING_UNKNOWN));
        } else {
            var placeholder = field.data('placeholder') || '';
            if (inheritable) placeholder = streamerInheritedLabel(inheritable.text, true);
            field.attr('placeholder', unknown ? STREAMER_SETTING_UNKNOWN : placeholder);
        }
        field.val(values[name]);
    });
}

function readStreamerSettingsForm() {
    var values = {};
    streamerSettingsFields().each(function () {
        var field = $(this);
        var value;
        if (field.attr('type') === 'checkbox') {
            value = field.prop('indeterminate') === true ? null : field.prop('checked') === true;
        } else if (this.validity && this.validity.badInput) {
            // A number box reads unfinished text such as "-" as empty:
            // give the checks text that isn't a number instead.
            value = 'not a number';
        } else {
            value = field.val();
        }
        values[field.attr('name')] = value;
    });
    return values;
}

// Enables the fields that apply to what the dialog shows now.
function showStreamerSettingsControls() {
    if (!streamerSettingsDialog) return;
    var form = $('#streamer-settings-form');
    var dialog = streamerSettingsDialog;
    var field = function (name) { return form.find(`[name="${name}"]`); };
    // Fields config.py writes in a way the dashboard can't change stay off.
    var off = function (name, condition) {
        field(name).prop('disabled', Boolean(condition) || dialog.saving || dialog.lockedFields.indexOf(name) !== -1);
    };
    streamerSettingsFields().each(function () { off($(this).attr('name'), false); });
    var locked = dialog.filterLocked;
    off('filter_enabled', locked);
    $('#streamer-settings-filter-locked').prop('hidden', !locked);
    $('#streamer-settings-filter-unknown').prop('hidden', !dialog.filterMaybeLocked);
    var filtering = field('filter_enabled').prop('checked') === true;
    ['filter_by', 'filter_where', 'filter_value'].forEach(function (name) {
        off(name, !filtering);
    });
    off('streak_only_minutes', field('streak_only').prop('checked') !== true);
    off('points_limit', field('no_points_limit').prop('checked') === true);
    // A streamer's limit of None takes the global one, so No limit is only
    // a choice when none is set there.
    off('no_points_limit', dialog.pointsLimit !== null && field('no_points_limit').prop('checked') !== true);
    $('#streamer-settings-points-limit-note')
        .text(dialog.pointsLimit === undefined
            ? 'The global streamer_settings in config.py may set a limit, so this streamer can have its own limit but not none.'
            : `The global streamer_settings in config.py set a limit of ${dialog.pointsLimit}, so this streamer can have its own limit but not none.`)
        .prop('hidden', dialog.pointsLimit === null);
    $('#streamer-settings-locked')
        .text(dialog.allLocked
            ? 'config.py sets this streamer\'s settings in a way the dashboard can\'t change. Edit them in config.py.'
            : 'The settings shown disabled are set in config.py in a way the dashboard can\'t change. Edit them in config.py.')
        .prop('hidden', !dialog.lockedFields.length);
    $('#streamer-settings-save').prop('disabled', dialog.saving || dialog.allLocked);
    // On Global default, the global mode decides (and may be unknown).
    var mode = streamerDelayMode({ bet_delay_mode: field('bet_delay_mode').val() }, dialog.context);
    var share = mode.mode === 'PERCENTAGE';
    $('#streamer-settings-delay-label').text(share ? 'Delay (share of the window, 0 to 1)' : 'Delay (seconds)');
    field('bet_delay').attr('max', share ? 1 : null);
}

function showStreamerSettingsError(error) {
    $('#streamer-settings-error').text(error ? error.message : '').prop('hidden', !error);
}

// While a save is out, nothing in the dialog can change and it can't close,
// so what the reply reports is what the dialog shows.
function showStreamerSettingsBusy(saving) {
    if (streamerSettingsDialog) streamerSettingsDialog.saving = saving;
    // The card keeps the focus while every control in it is disabled.
    if (saving) $('#streamer-settings-form').focus();
    streamerSettingsFields().prop('disabled', saving);
    $('#streamer-settings-close, #streamer-settings-cancel').prop('disabled', saving);
    $('#streamer-settings-save').prop('disabled', saving).toggleClass('is-loading', saving);
    if (!saving) showStreamerSettingsControls();
}

// Tab and Shift+Tab stay inside the dialog while it is open, unless the
// discard question is shown over it: keepConfirmDialogFocus() keeps them on
// the question then.
function keepStreamerSettingsFocus(event) {
    if (event.key !== 'Tab' || !streamerSettingsDialog) return;
    if ($('#confirm-modal').hasClass('is-active')) return;
    var focusable = $('#streamer-settings-modal').find('input, select, button').filter(function () {
        return !this.disabled && this.offsetParent !== null;
    }).get();
    if (!focusable.length) {
        event.preventDefault();
        $('#streamer-settings-form').focus();
        return;
    }
    var first = focusable[0];
    var last = focusable[focusable.length - 1];
    var card = $('#streamer-settings-form')[0];
    if (event.shiftKey && (document.activeElement === first || document.activeElement === card)) {
        // From the card itself (focused during a save), back is the last.
        event.preventDefault();
        last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
    }
}

function saveStreamerSettingsDialog(event) {
    event.preventDefault();
    var dialog = streamerSettingsDialog;
    if (!dialog || dialog.saving) return;
    // A reload or another save may have redrawn the rows since the dialog
    // opened: check against what config.py has now.
    var rows = streamerRows(dialog.username).get();
    if (!rows.length) {
        showStreamerSettingsError({ message: `${dialog.username} is no longer in the Streamers list, so the settings can't be saved. Close the dialog.` });
        $('#streamer-settings-cancel').focus();
        return;
    }
    var duplicate = shownDuplicateStreamer();
    if (duplicate !== null) {
        // The server refuses every save while any username is listed twice.
        showStreamerSettingsError({ message: duplicateStreamerMessage(duplicate) });
        $('#streamer-settings-cancel').focus();
        return;
    }
    var row = rows[0];
    var raw = readStreamerSettingsForm();
    var access = streamerSettingsAccess($(row));
    // The fields were drawn for what the dashboard could change then. If
    // that has changed, the user's entries can't be read against it: leave
    // the form as it is and have the dialog drawn again.
    if (['filterLocked', 'filterMaybeLocked', 'allLocked'].some(function (name) { return access[name] !== dialog[name]; })) {
        showStreamerSettingsError({ message: 'config.py changed since this dialog opened, and what the dashboard can change for this streamer is now different. Close the dialog and open it again.' });
        $('#streamer-settings-cancel').focus();
        return;
    }
    Object.assign(dialog, access);
    // Only enables and disables fields: it never changes their values.
    showStreamerSettingsControls();
    // Changes are read against what the dialog opened with, and checked
    // against what config.py has now.
    var changes = streamerSettingsChanges(dialog.initial, raw,
        Object.assign({}, dialog.context, { initialUnknown: dialog.initialUnknown }));
    var changedKeys = Object.keys(changes.settings || {}).filter(function (name) { return name !== 'bet'; })
        .concat(Object.keys((changes.settings && changes.settings.bet) || {}).map(function (name) { return `bet.${name}`; }));
    if (streamerSettingsFieldsOf(changedKeys).some(function (name) { return dialog.lockedFields.indexOf(name) !== -1; })) {
        showStreamerSettingsError({ message: 'config.py changed since this dialog opened, and a setting you changed is now one the dashboard can\'t change. Close the dialog and open it again.' });
        $('#streamer-settings-cancel').focus();
        return;
    }
    if (changes.error) {
        showStreamerSettingsError(changes.error);
        $('#streamer-settings-form').find(`[name="${changes.error.field}"]`).focus();
        return;
    }
    if (!Object.keys(changes.settings).length) {
        showStreamerSettingsError({ message: 'Nothing has changed. Change a setting, or close the dialog.' });
        return;
    }
    showStreamerSettingsError(null);
    showStreamerSettingsBusy(true);
    var username = dialog.username;
    // A save that got no answer may still be written. The dialog stays busy
    // until the reload after it says what became of it, so nothing in it
    // changes meanwhile and a retry is read against what config.py holds
    // then. The save's result and that reload's report may come in either
    // order: whichever comes second acts on both.
    var answered = false;
    var lost = false;
    var outcome = null;
    updateWebConfig(
        { action: 'update_streamer', username: username, settings: changes.settings },
        `${username} settings were saved. Restart the miner to apply them.`,
        null, null, {
            // The dialog shows a failure itself, so no toast repeats it.
            quietErrors: true,
            // After any failed save; only a lost one waits for it.
            reloaded: function (reload) {
                if (!answered) {
                    outcome = reload;
                } else if (lost) {
                    reportLostStreamerSettingsSave(dialog, username, reload);
                }
            }
        }
    ).then(function (result) {
        answered = true;
        var xhr = result && result.error;
        lost = Boolean(result && !result.ok && configOutcomeUnknown(xhr));
        if (lost) {
            if (outcome) {
                reportLostStreamerSettingsSave(dialog, username, outcome);
            } else if (streamerSettingsDialog === dialog) {
                showStreamerSettingsError({ message: 'The miner did not answer. Checking whether the settings were saved...' });
            }
            return;
        }
        if (streamerSettingsDialog !== dialog) return;
        showStreamerSettingsBusy(false);
        if (result && result.ok) {
            closeStreamerSettings();
            return;
        }
        var message = 'The settings were not saved. Check them and try again.';
        if (xhr && xhr.responseJSON && xhr.responseJSON.error) message = xhr.responseJSON.error;
        showStreamerSettingsError({ message: message });
        $('#streamer-settings-save').focus();
    });
}

// What became of a Configure dialog save that got no answer, as the reload
// after it reported it (configWriteOutcomeMessage()). The dialog was kept
// busy until now: applied, it closes; otherwise it shows why and keeps what
// the user entered, so Save sends it again.
function reportLostStreamerSettingsSave(dialog, username, reload) {
    var message = reload.ok ? configWriteOutcomeMessage(reload.request) : null;
    var applied = Boolean(message) && reload.request.status === 'applied';
    var savedText = `The miner's answer was lost, but the ${username} settings were saved after all. Restart the miner to apply them.`;
    if (streamerSettingsDialog !== dialog) {
        // It can't close while busy; should it be gone, a toast says it.
        if (applied) showConfigMessage(savedText, false);
        else if (message) showConfigMessage(message.text, message.isError);
        return;
    }
    showStreamerSettingsBusy(false);
    if (applied) {
        closeStreamerSettings();
        showConfigMessage(savedText, false);
        return;
    }
    showStreamerSettingsError({
        message: message ? message.text
            : 'The miner did not answer, so the settings may or may not have been saved. Close the dialog and check them before trying again.'
    });
    $('#streamer-settings-save').focus();
}

function saveCategorySettings(event) {
    event.preventDefault();
    var button = $(this).find('button[type="submit"]');
    updateWebConfig({
        action: 'update_category',
        values: {
            limit: Number($('#category-limit').val()),
            sort: $('#category-sort').val(),
            refresh_interval_hours: Number($('#category-refresh').val()),
            drops_enabled: $('#category-drops-enabled').prop('checked')
        }
    }, 'Category settings were saved. Restart the miner to apply them.', button, this);
}

var RESTART_POLL_INTERVAL_MS = 2000;
var RESTART_GIVE_UP_MS = 3 * 60 * 1000;

// The miner process that sent this answer: its X-Miner-Instance header, or,
// when a proxy dropped the header, the miner_instance in its JSON body (from the
// /miner-instance probe or the restart request). The body may be parsed
// already or still be text; text that isn't JSON (an empty body, a proxy's
// HTML page) names no process. Null when neither names one.
function minerInstanceOf(xhr, data) {
    var instance = xhr && typeof xhr.getResponseHeader === 'function'
        ? xhr.getResponseHeader('X-Miner-Instance')
        : null;
    if (instance) {
        return instance;
    }
    if (typeof data === 'string') {
        try {
            data = JSON.parse(data);
        } catch (e) {
            return null;
        }
    }
    // A key of our own: a proxy's JSON error (an RFC 9457 problem, say) can
    // carry an "instance" of its own that names no miner process.
    if (data && typeof data === 'object'
        && typeof data.miner_instance === 'string' && data.miner_instance) {
        return data.miner_instance;
    }
    return null;
}

// Whether a failed probe that named no miner process shows the miner gone,
// rather than an error from a server that is still up or a probe that proves
// nothing either way. It is gone when the connection failed outright (refused
// or reset: jQuery reports status 0 with "error"), or when a proxy says it
// couldn't reach its upstream (502, 503, 504, or Cloudflare's 520 to 524). A
// timeout or an aborted probe doesn't count: the old process may just be slow
// while it shuts down. Any other error (a 404 or 500, a proxy's 401) leaves
// the old process possibly still running, and taking it as the restart would
// reload the page before the restart lands.
var PROXY_UPSTREAM_DOWN_STATUSES = [502, 503, 504, 520, 521, 522, 523, 524];

function probeSawServerDown(xhr, textStatus) {
    var status = xhr ? xhr.status : 0;
    if (!status) {
        return textStatus === 'error';
    }
    return PROXY_UPSTREAM_DOWN_STATUSES.indexOf(status) !== -1;
}

// Calls onBack once a new miner process answers, or onGiveUp after
// RESTART_GIVE_UP_MS. Each process has its own instance ID, which it sends in
// the X-Miner-Instance header of every response and in the body of
// /miner-instance (served without authentication). Polling that until it names
// a process other than previousInstance tells the new process from the old
// one, which keeps answering until the restart lands. Only when an answer
// names no process at all (neither header nor a readable body), or the page
// doesn't know the old process, does the server going away and answering again
// count as the restart instead. A restart that falls entirely between two
// probes then goes unnoticed and the page gives up with a message, which is
// safer than reloading while the old process is still running.
function waitForMinerRestart(previousInstance, onBack, onGiveUp) {
    var started = Date.now();
    var sawServerDown = false;
    function schedule() {
        if (Date.now() - started >= RESTART_GIVE_UP_MS) {
            onGiveUp();
            return;
        }
        setTimeout(poll, RESTART_POLL_INTERVAL_MS);
    }
    // Whether an answer from instance (null when it named no process) is the
    // restart having landed. An answer from the old process shows it is
    // still up, so any earlier sign of the server going away was something
    // else, and a later answer that names no process must not count as the
    // new one because of it. Without both names to compare, only an answer
    // that succeeded after the server went away counts as it coming back.
    function answeredBy(instance, succeeded) {
        if (instance && previousInstance) {
            if (instance === previousInstance) {
                sawServerDown = false;
                return false;
            }
            return true;
        }
        return succeeded && sawServerDown;
    }
    function poll() {
        $.ajax({
            url: typeof minerProbeUrl === 'undefined' ? './miner-instance' : minerProbeUrl,
            method: 'GET',
            // Read as text and parsed in minerInstanceOf: with 'json', a 2xx
            // whose body isn't JSON (a proxy's page, an empty body) would
            // land in fail() as a parse error, and a server that answers
            // again after going away would never count as back.
            dataType: 'text',
            cache: false,
            timeout: 5000
        }).done(function (data, status, xhr) {
            if (answeredBy(minerInstanceOf(xhr, data), true)) {
                onBack();
                return;
            }
            schedule();
        }).fail(function (xhr, textStatus) {
            // An error that names a miner process (a 403 from the new one,
            // say) came from one that is running, so the server hasn't gone
            // away; one that names no process may show it gone.
            var instance = minerInstanceOf(xhr, xhr && xhr.responseText);
            if (answeredBy(instance, false)) {
                onBack();
                return;
            }
            if (!instance && probeSawServerDown(xhr, textStatus)) {
                sawServerDown = true;
            }
            schedule();
        });
    }
    schedule();
}

function restartMiner() {
    // acceptedBy is the instance that took the restart request, the one that
    // is about to go away. Without it (no answer reached us) the page's own.
    function restartRequested(acceptedBy) {
        showConfigMessage('Restart requested. This page reloads when the miner is back.', false);
        var servedBy = acceptedBy || (typeof minerInstance === 'undefined' ? null : minerInstance);
        waitForMinerRestart(servedBy, function () {
            location.reload();
        }, function () {
            // Giving up proves nothing either way: the miner may still be
            // down, or back behind a proxy that hides which process answers.
            $('#restart-miner').prop('disabled', false);
            showConfigMessage('Could not confirm within 3 minutes that the miner restarted. Check its logs, then reload this page.', true);
        });
    }
    // The Add forms aren't tracked by configEdits. A reload clears them too.
    var hasDrafts = configEdits.keys().length > 0
        || $('#new-streamer').val().trim() !== ''
        || $('#new-category').val().trim() !== '';
    showConfirmDialog({
        title: 'Restart the miner?',
        message: hasDrafts
            ? 'The dashboard will reload and discard any unsaved changes. Cancel to save your edits or finish adding a streamer or category first.'
            : 'Settings that require a restart (per-streamer, constructor, analytics and most mining changes) take effect immediately after it. The dashboard will be briefly unavailable.',
        confirmLabel: 'Restart',
        onConfirm: function () {
            var button = $('#restart-miner').prop('disabled', true);
            // Sent once the Config tab's saves made before it are answered,
            // so the miner restarts with them written. A save can take up to
            // its timeout (and the reload after it), so say why nothing
            // happens yet.
            if (typeof configRequests.pending === 'function' && configRequests.pending()) {
                showConfigMessage("Waiting for the Config tab's saves to finish before restarting...", false);
            }
            configRequests.after(function () {
                return sendRestartRequest(button, restartRequested);
            }).then(null, function (error) {
                console.error('The restart could not be requested:', error);
                button.prop('disabled', false);
                showConfigMessage('Unable to request a restart.', true);
            });
        }
    });
}

// Asks the miner to restart; restartRequested(acceptedBy) runs once it has
// accepted (see restartMiner()). Returns a promise that resolves once the
// request is answered (or fails), or after CONFIG_REQUEST_TIMEOUT_MS if it
// never is, so the Config tab's saves made after it wait for it without
// being held up for good. It never rejects: the handlers below report the
// outcome.
function sendRestartRequest(button, restartRequested) {
    var finished = false;
    var timer = null;
    var resolveSettled;
    var settled = new Promise(function (resolve) {
        resolveSettled = resolve;
    });
    function settle() {
        if (finished) return;
        finished = true;
        if (timer !== null) clearTimeout(timer);
        resolveSettled();
    }
    $.ajax({
        url: '/config/restart',
        method: 'POST',
        // Each handler settles first, so a handler that throws still lets
        // the saves after the restart go.
        success: function (data, status, xhr) {
            settle();
            restartRequested(minerInstanceOf(xhr, data));
        },
        error: function (xhr) {
            settle();
            if (xhr.status === 0) {
                // No answer at all: the request may never have
                // reached the miner, or the response was lost after
                // it accepted the restart. Re-enabling the button
                // now could restart the new process a second time,
                // so first watch for a new instance, and only report
                // a failure if none shows up.
                showConfigMessage('No answer from the miner. Checking whether it is restarting...', false);
                waitForMinerRestart(typeof minerInstance === 'undefined' ? null : minerInstance, function () {
                    location.reload();
                }, function () {
                    button.prop('disabled', false);
                    showConfigMessage('Could not confirm that the miner restarted: the restart may not have been requested. Check its logs or reload this page before trying again.', true);
                });
                return;
            }
            button.prop('disabled', false);
            showConfigMessage(xhr.responseJSON && xhr.responseJSON.error
                ? xhr.responseJSON.error : 'Unable to request a restart.', true);
        }
    });
    // Not started when the request was answered at once.
    if (!finished) {
        timer = setTimeout(function () {
            timer = null;
            settle();
        }, CONFIG_REQUEST_TIMEOUT_MS);
    }
    return settled;
}

function saveSourceSettings(event) {
    event.preventDefault();
    // Read-only switches: a save would write over settings they can't show.
    if (!$('#source-settings-note').prop('hidden')) return;
    var values = sourceSaveValues($('[data-source]').map(function () {
        return { source: $(this).data('source'), checked: $(this).prop('checked'), disabled: $(this).prop('disabled') };
    }).get());
    var order = $('#source-settings-list .config-source').map(function () {
        return $(this).data('source-row');
    }).get();
    var button = $(this).find('button[type="submit"]');
    var payload = {
        action: 'update_sources',
        values: values,
        order: order,
        category_drops_override_streamers: $('#category-drops-override-streamers').prop('checked')
    };
    // Read-only: the server would refuse the whole save for it.
    if (!$('#wildcard-quests').prop('disabled')) {
        payload.wildcard_quests = $('#wildcard-quests').prop('checked');
    }
    updateWebConfig(payload, 'Stream sources were saved. The switches apply when the miner reloads config.py; a new order applies after a restart.', button, this);
}

function saveLoggingSettings(event) {
    event.preventDefault();
    var button = $(this).find('button[type="submit"]');
    updateWebConfig({
        action: 'update_logging',
        values: {
            console_level: $('#console-log-level').val(),
            file_level: $('#file-log-level').val(),
            daily_report: $('#daily-report-enabled').prop('checked'),
            daily_report_time: $('#daily-report-time').val()
        }
    }, 'Logging settings were saved. Restart the miner to apply them.', button, this);
}

function toggleUpdateInterval() {
    $('#update-check-interval').prop(
        'disabled',
        $('#update-check-startup-only').prop('checked')
    );
}

function saveUpdateSettings(event) {
    event.preventDefault();
    var button = $(this).find('button[type="submit"]');
    var startupOnly = $('#update-check-startup-only').prop('checked');
    updateWebConfig({
        action: 'update_updates',
        values: {
            enabled: $('#update-check-enabled').prop('checked'),
            interval_hours: startupOnly ? undefined : Number($('#update-check-interval').val()),
            startup_only: startupOnly
        }
    }, 'Update-check settings were saved. Restart the miner to apply them.', button, this);
}

function saveLoginSettings(event) {
    event.preventDefault();
    var button = $(this).find('button[type="submit"]');
    updateWebConfig({
        action: 'update_login',
        values: { android: $('#android-login-enabled').prop('checked') }
    }, 'Login settings were saved. Restart the miner to apply them.', button, this);
}

// The History settings as loaded (normalizeHistorySettings() in
// history_settings.js); only the fields changed from these are saved.  null
// until a config has rendered, so a save before that writes nothing.
var loadedHistorySettings = null;

// Saves compare the form with loadedHistorySettings, so it is always what
// config.py holds now, even while an edited field keeps the user's value.
function renderHistorySettings(history) {
    loadedHistorySettings = normalizeHistorySettings(history);
    var form = historySettingsForm(loadedHistorySettings);
    $('#history-retention-days')
        .attr('placeholder', form.retentionPlaceholder)
        .attr('max', form.retentionMax === '' ? null : form.retentionMax);
    showConfigValue('#history-retention-days', function (field) { field.val(form.retentionValue); });
    showConfigValue('#history-import-analytics', function (field) {
        field.prop('checked', form.importChecked).prop('indeterminate', form.importIndeterminate);
    });
    $('#history-retention-override').text(form.note).toggle(Boolean(form.note));
}

function historySettingsFormValues() {
    var importBox = $('#history-import-analytics');
    return {
        retention: $('#history-retention-days').val(),
        importChecked: importBox.prop('checked'),
        importIndeterminate: importBox.prop('indeterminate')
    };
}

function saveHistorySettings(event) {
    event.preventDefault();
    var button = $(this).find('button[type="submit"]');
    var values = historySettingsChanges(loadedHistorySettings, historySettingsFormValues());
    if (values === null) {
        showConfigMessage('The History settings have not loaded yet. Reload the page and try again.', true);
        return;
    }
    if (!Object.keys(values).length) {
        // The form matches config.py, so later redraws update it again.
        configEdits.forget('history-retention-days');
        configEdits.forget('history-import-analytics');
        showConfigMessage('No History settings were changed.', false);
        return;
    }
    updateWebConfig({
        action: 'update_history',
        values: values
    }, 'History settings were saved. Restart the miner to apply them.', button, this);
}

function renderNotificationSettings(config) {
    var container = $('#notification-settings');
    var open = openConfigRows(container, 'data-provider');
    rebuildConfigRows(container, function () {
        Object.keys(config.notification_schemas || {}).forEach(function (provider) {
            drawNotificationCard(container, provider, config);
        });
    });
    reopenConfigRows(container, 'data-provider', open);
    container.children('.notification-config').each(function () {
        showNotificationEnabled($(this));
    });
    $('.save-notification').off('click').on('click', saveNotificationSettings);
    $('.test-notification').off('click').on('click', sendTestNotification);
    $('.event-capsule').off('click').on('click', function () {
        var capsule = $(this);
        var selected = capsule.attr('aria-pressed') !== 'true';
        capsule.attr('aria-pressed', selected ? 'true' : 'false');
        capsule.toggleClass('is-link', selected);
        configEdits.mark(editKeyOf(capsule.closest('.event-capsules')[0]));
    });
}

// Sets a notification card's Enabled/Disabled tag from its Enabled box, so
// a box the user ticked (and kept through a redraw) isn't shown as Disabled.
function showNotificationEnabled(card) {
    var enabled = card.find('[data-notification-enabled]').prop('checked') === true;
    card.children('summary').find('.tag').text(enabled ? 'Enabled' : 'Disabled');
}

// Draws provider's card from config, the settings as config.py holds them.
function drawNotificationCard(container, provider, config) {
    var schema = config.notification_schemas[provider];
    var state = config.notifications[provider];
    var card = $('<details>').addClass('notification-config config-item').attr('data-provider', provider);
    var summary = $('<summary>').append($('<strong>').text(provider.charAt(0).toUpperCase() + provider.slice(1)));
    summary.append($('<span>').addClass('tag').text(state.enabled ? 'Enabled' : 'Disabled'));
    card.append(summary);
    var fields = $('<div>').addClass('config-settings-grid notification-fields');
    var enabled = $('<input>').attr({ type: 'checkbox', 'data-notification-enabled': true }).prop('checked', state.enabled);
    fields.append($('<label>').addClass('checkbox config-checkbox').append(enabled).append(' Enabled'));
    schema.fields.forEach(function (name) {
        fields.append(buildNotificationField(name, state.fields[name], false, false, config.notification_event_options));
    });
    schema.secrets.forEach(function (name) {
        fields.append(buildNotificationField(name, '', true, state.secrets[name] === true, config.notification_event_options));
    });
    var actions = $('<div>').addClass('config-item-actions notification-actions');
    actions.append($('<button>').addClass('button is-small is-link save-notification').attr('type', 'button').text('Save notification'));
    actions.append($('<button>')
        .addClass('button is-small test-notification')
        .attr('type', 'button')
        .prop('disabled', state.test_available !== true)
        .text('Send test'));
    fields.append(actions);
    card.append(fields);
    enabled.attr('data-edit-key', `notification:${provider}:enabled`);
    fields.find('[data-field]').each(function () {
        $(this).attr('data-edit-key', `notification:${provider}:${$(this).attr('data-field')}`);
    });
    container.append(card);
}

function buildNotificationField(name, value, secret, configured, eventOptions) {
    var label = $('<label>').addClass('label').text(name.replace(/_/g, ' '));
    var booleanFields = ['disable_notification', 'use_ssl', 'starttls', 'embeds', 'rate_limit', 'drop_repeats'];
    var arrayFields = ['events', 'recipients', 'tags'];
    var numberFields = ['chat_id', 'message_thread_id', 'port', 'priority'];
    var input;
    if (name === 'events') {
        var selectedEvents = Array.isArray(value) ? value : [];
        var eventField = $('<div>').addClass('notification-event-field');
        var capsules = $('<div>').addClass('event-capsules').attr({ 'data-field': name, 'data-array': 'true' });
        (eventOptions || []).forEach(function (eventName) {
            var selected = selectedEvents.indexOf(eventName) !== -1;
            capsules.append($('<button>')
                .addClass('button is-small event-capsule')
                .toggleClass('is-link', selected)
                .attr({ type: 'button', 'data-event': eventName, 'aria-pressed': selected ? 'true' : 'false' })
                .text(eventName.replace(/_/g, ' ')));
        });
        return eventField.append($('<span>').addClass('label').text('events')).append(capsules);
    }
    if (booleanFields.indexOf(name) !== -1) {
        input = $('<input>').attr({ type: 'checkbox', 'data-field': name }).prop('checked', value === true);
        return $('<label>').addClass('checkbox config-checkbox').append(input).append(` ${name.replace(/_/g, ' ')}`);
    }
    input = $('<input>').addClass('input').attr({
        type: secret ? 'password' : (numberFields.indexOf(name) !== -1 ? 'number' : 'text'),
        'data-field': name,
        'data-secret': secret ? 'true' : 'false',
        'data-array': arrayFields.indexOf(name) !== -1 ? 'true' : 'false',
        autocomplete: secret ? 'new-password' : 'off',
        placeholder: secret && configured ? 'Configured — leave blank to keep' : ''
    }).val(arrayFields.indexOf(name) !== -1 && Array.isArray(value) ? value.join(', ') : (value == null ? '' : value));
    return label.append(input);
}

function saveNotificationSettings() {
    var button = $(this);
    var card = button.closest('.notification-config');
    var values = { enabled: card.find('[data-notification-enabled]').prop('checked') };
    card.find('[data-field]').each(function () {
        var input = $(this);
        var name = input.data('field');
        var value;
        if (input.hasClass('event-capsules')) {
            value = input.find('.event-capsule[aria-pressed="true"]').map(function () {
                return $(this).data('event');
            }).get();
        } else {
            value = input.attr('type') === 'checkbox' ? input.prop('checked') : input.val().trim();
        }
        if (input.data('secret') && value === '') return;
        if (name === 'message_thread_id' && value === '') value = null;
        if (input.data('array') && !Array.isArray(value)) value = value ? value.split(',').map(item => item.trim()).filter(Boolean) : [];
        if (input.attr('type') === 'number' && value !== '' && value !== null) value = Number(value);
        values[name] = value;
    });
    var provider = card.data('provider');
    updateWebConfig({ action: 'update_notification', provider: provider, values: values }, `${provider} notification settings were saved. Restart the miner to apply them.`, button, card);
}

function sendTestNotification() {
    var button = $(this).prop('disabled', true);
    var provider = button.closest('.notification-config').data('provider');
    $.ajax({
        url: `/config/notifications/${encodeURIComponent(provider)}/test`,
        method: 'POST'
    }).done(function (response) {
        showConfigMessage(response.message || 'Test notification sent.', false);
    }).fail(function (xhr) {
        showConfigMessage(xhr.responseJSON && xhr.responseJSON.error
            ? xhr.responseJSON.error : 'Unable to send test notification.', true);
    }).always(function () {
        button.prop('disabled', false);
    });
}

$('.dropdown').click(() => {
    $('.dropdown').toggleClass('is-active');
});

// Input date
$('#startDate').change(() => {
    startDate = new Date(`${$('#startDate').val()}T00:00:00`);
    getStreamerData(currentStreamer);
});
$('#endDate').change(() => {
    endDate = new Date(`${$('#endDate').val()}T00:00:00`);
    getStreamerData(currentStreamer);
});
