// The Config tab's unsaved edits (assets/script.js), kept in its own file so
// tests/js/config-edits.test.js can drive it without a browser.
//
// Every save on the Config tab redraws the tab from the config.py it sends
// back. A field the user changed since it was last drawn keeps what they
// entered instead, until a save of its own section succeeds. Each field has a
// key: its element id, or for the rows the tab builds (streamers, stream
// sources, notifications) a key naming the row and the setting.

function createConfigEdits() {
    // key -> the number of the edit that changed it last.
    var edits = Object.create(null);
    var counter = 0;
    return {
        // The user changed the field.
        mark: function (key) {
            if (key) edits[key] = ++counter;
        },
        isEdited: function (key) {
            return Boolean(key) && key in edits;
        },
        // Draws config.py's value with draw() unless the user changed the
        // field since it was last drawn.
        show: function (key, draw) {
            if (!(key && key in edits)) draw();
        },
        // The field shows what config.py holds again (it can't be edited
        // now, say), so a later redraw updates it.
        forget: function (key) {
            delete edits[key];
        },
        // A save of the fields with these keys is being sent. Pass the result
        // to saved() when it succeeds.
        savePoint: function (keys) {
            return { keys: (keys || []).slice(), counter: counter };
        },
        // The save succeeded, so its fields show what config.py now holds:
        // they count as unchanged, except those the user changed again after
        // the save was sent.
        saved: function (point) {
            if (!point) return;
            point.keys.forEach(function (key) {
                if (key in edits && edits[key] <= point.counter) delete edits[key];
            });
        },
        // Forgets the edits of fields no longer on the tab (a removed
        // streamer's settings), so adding it back draws what config.py holds.
        keep: function (liveKeys) {
            var live = Object.create(null);
            (liveKeys || []).forEach(function (key) { live[key] = true; });
            Object.keys(edits).forEach(function (key) {
                if (!live[key]) delete edits[key];
            });
        },
        keys: function () {
            return Object.keys(edits);
        }
    };
}

// The drafts to keep from fields, a list of { key, read() }: read()'s value
// for each field the user changed, by key (the first field, if two share one).
function fieldDrafts(edits, fields) {
    var drafts = {};
    (fields || []).forEach(function (field) {
        if (!edits.isEdited(field.key) || Object.prototype.hasOwnProperty.call(drafts, field.key)) return;
        drafts[field.key] = field.read();
    });
    return drafts;
}

// Puts fieldDrafts()'s drafts back into rebuilt fields, a list of
// { key, disabled, write(draft) }. A field that is disabled now (read-only,
// or locked by config.py) can't be changed, so its edit is dropped and it
// keeps the value config.py holds.
function restoreFieldDrafts(edits, fields, drafts) {
    var restored = {};
    (fields || []).forEach(function (field) {
        if (!Object.prototype.hasOwnProperty.call(drafts, field.key)) return;
        // A draft goes back once, so two fields with one key can't pass the
        // same element between them.
        if (Object.prototype.hasOwnProperty.call(restored, field.key)) return;
        restored[field.key] = true;
        if (field.disabled) {
            edits.forget(field.key);
            return;
        }
        field.write(drafts[field.key]);
    });
}

// A Config tab field's key: its data-edit-key attribute, or its id.
function editKeyOf(element) {
    if (!element) return '';
    return element.getAttribute('data-edit-key') || element.id || '';
}

// Puts kept, the user's own element for a field, in place of rebuilt, the
// element just drawn for it from config.py. kept keeps its value (a number
// box's unfinished text, say), and takes rebuilt's attributes (placeholder,
// title, limits), which come from config.py.
function putBackElement(kept, rebuilt) {
    Array.prototype.slice.call(kept.attributes).forEach(function (attribute) {
        if (!rebuilt.hasAttribute(attribute.name)) kept.removeAttribute(attribute.name);
    });
    Array.prototype.slice.call(rebuilt.attributes).forEach(function (attribute) {
        kept.setAttribute(attribute.name, attribute.value);
    });
    rebuilt.parentNode.replaceChild(kept, rebuilt);
}

// Field elements as fieldDrafts() and restoreFieldDrafts() use them. A
// changed field's draft is its element itself, which restoreFieldDrafts()
// puts back into the rebuilt row with putBackElement().
function elementFields(elements) {
    return Array.prototype.map.call(elements || [], function (element) {
        return {
            key: editKeyOf(element),
            disabled: element.disabled === true,
            read: function () {
                return { element: element };
            },
            write: function (draft) {
                putBackElement(draft.element, element);
            }
        };
    });
}

// Sends the Config tab's /config requests one at a time, in the order they
// were made, so the replies are drawn in the order config.py was written: a
// slow reply never draws an older config.py over a newer one.
//
// options.send(payload) starts a request and returns a promise (a jqXHR) of
// config.py's settings: a GET for a null payload, else a POST of the action.
// A payload may be a function instead: it is called when the request is
// sent, once the requests before it are answered and drawn.
// options.render(config) draws them. options.edits is createConfigEdits()'s
// tracker. A request that hasn't answered after options.timeoutMs is aborted
// (when it has abort()) and fails, so it can't hold up the ones after it;
// options.setTimeout and options.clearTimeout default to the global ones.
// options.reloaded(result) is told how the reload after a failed action went,
// and options.reloadDelayMs(error) says how long to wait before it (see
// save()).
function createConfigRequests(options) {
    var edits = options.edits;
    var tail = Promise.resolve();
    // How many jobs are running or waiting their turn (see pending()).
    var queued = 0;
    var startTimer = options.setTimeout || function (callback, ms) { return setTimeout(callback, ms); };
    var stopTimer = options.clearTimeout || function (timer) { clearTimeout(timer); };

    function sendWithTimeout(payload) {
        var request = options.send(payload);
        if (!options.timeoutMs) return request;
        return new Promise(function (resolve, reject) {
            var timer = startTimer(function () {
                timer = null;
                reject({ status: 0, statusText: 'timeout' });
                if (request && typeof request.abort === 'function') request.abort();
            }, options.timeoutMs);
            Promise.resolve(request).then(function (config) {
                if (timer !== null) stopTimer(timer);
                resolve(config);
            }, function (error) {
                if (timer !== null) stopTimer(timer);
                reject(error);
            });
        });
    }

    // Runs job() once the jobs before it are done; job returns a promise.
    // The job counts as queued from now until that promise settles, or until
    // job throws (tail.then() turns that into a rejection).
    function enqueue(job) {
        queued += 1;
        function done() {
            queued -= 1;
        }
        var run = tail.then(job);
        tail = run.then(done, done);
        return run;
    }

    // A payload function or options.send that throws fails the request
    // like a refused one, instead of leaving it unanswered.
    function request(payload) {
        try {
            return sendWithTimeout(typeof payload === 'function' ? payload() : payload);
        } catch (error) {
            return Promise.reject(error);
        }
    }

    // Draws a reply. The request worked even if drawing it fails, so the
    // error is passed on with the result instead of failing it.
    function drawn(config) {
        try {
            options.render(config);
        } catch (error) {
            return { ok: true, config: config, renderError: error };
        }
        return { ok: true, config: config };
    }

    function reload() {
        return request(null).then(drawn, function (error) {
            return { ok: false, error: error };
        });
    }

    // Resolves after options.reloadDelayMs(error) milliseconds, or right away
    // when it gives none (or throws, so the reload still happens).
    function waitBeforeReload(error) {
        var ms = 0;
        try {
            ms = options.reloadDelayMs ? options.reloadDelayMs(error) : 0;
        } catch (ignored) {
            ms = 0;
        }
        if (!ms) return Promise.resolve();
        return new Promise(function (resolve) {
            startTimer(resolve, ms);
        });
    }

    // Redraws the tab from config.py, keeping the user's edits. Resolves with
    // { ok: true, config }, plus renderError when the tab couldn't be drawn,
    // or { ok: false, error }.
    function load() {
        return enqueue(reload);
    }

    // Sends one Config tab action. keys are the fields whose values it
    // sends: once it succeeds they show config.py's values again, unless
    // the user changed them after this call. Edits elsewhere stay, and a
    // failed save keeps every edit. Resolves like load(), as soon as the
    // action is answered.
    //
    // A failed action may still have been applied (it got no answer), or
    // have moved rows on the page (a refused drag), so the tab is reloaded
    // from config.py before the next request is sent: requests built when
    // they are sent build on what config.py holds. options.reloaded(result)
    // gets that reload's result, like load()'s.
    //
    // options.reloadDelayMs(error) is how long to wait before that reload,
    // in milliseconds (0 or none: right away). An action that got no answer
    // may still be waiting on the server, and a reload sent right away could
    // be answered before it is written. The next request waits for the delay
    // too.
    function save(payload, keys) {
        var point = edits.savePoint(keys);
        return new Promise(function (resolve) {
            enqueue(function () {
                return request(payload).then(function (config) {
                    edits.saved(point);
                    resolve(drawn(config));
                }, function (error) {
                    resolve({ ok: false, error: error });
                    return waitBeforeReload(error).then(reload).then(function (result) {
                        if (options.reloaded) options.reloaded(result);
                    });
                });
            }).catch(function (error) {
                // Only reached when the job itself throws (edits.saved(),
                // say): resolve() does nothing if the action was answered.
                resolve({ ok: false, error: error });
            });
        });
    }

    // Runs job() once the requests made before it are answered (and the tab
    // reloaded after a failed one); the requests made after it wait for the
    // promise job returns.
    function after(job) {
        return enqueue(job);
    }

    // True while a load, save or after() job is running or waiting its turn,
    // so a job queued now would not run straight away. A failed save counts
    // until its reload (and the delay before it) is done.
    function pending() {
        return queued > 0;
    }

    return { load: load, save: save, after: after, pending: pending };
}

// True when a /config request got no answer from the miner, so the miner may
// still have applied it: it timed out or the connection failed (status 0),
// or a reverse proxy answered 502, 503 or 504 for it. The miner's own answers
// carry its X-Miner-Instance header, so a 503 from the miner itself is a
// refusal like any other.
function configOutcomeUnknown(error) {
    if (!error) return false;
    if (error.status === 0) return true;
    if ([502, 503, 504].indexOf(error.status) === -1) return false;
    var instance = typeof error.getResponseHeader === 'function'
        ? error.getResponseHeader('X-Miner-Instance')
        : null;
    return !instance;
}

// Rebuilds a container's rows with build(drafts), giving the user's changed
// fields back to the rebuilt rows. rows works on the container:
// rows.fields() lists its fields (elementFields()), rows.detach() takes its
// rows out and returns them, rows.putBack(old) puts old back in their place
// (dropping anything build() drew), and rows.discard(old) throws them away.
// If build() throws, the old rows, with the user's fields in them, are put
// back and the error is thrown on.
function rebuildRows(edits, rows, build) {
    var drafts = fieldDrafts(edits, rows.fields());
    var old = rows.detach();
    try {
        build(drafts);
    } catch (error) {
        rows.putBack(old);
        throw error;
    }
    restoreFieldDrafts(edits, rows.fields(), drafts);
    rows.discard(old);
}

// The orders lists were dragged into whose reorder requests haven't
// finished. Until they do, a reply to another request (drawn first, since
// requests go one at a time) shows the dragged order, not config.py's old one.
// start(list, order) returns a token for finish(list, token), which ends it
// unless the list was dragged again since. arrange(list, items, nameOf) puts
// items, config.py's list, in the dragged order, matching them to it by
// nameOf(item), or by the items themselves when nameOf is left out.
function createPendingOrders() {
    var pending = {};
    var counter = 0;
    return {
        start: function (list, order) {
            counter += 1;
            pending[list] = { order: order.slice(), token: counter };
            return counter;
        },
        finish: function (list, token) {
            if (pending[list] && pending[list].token === token) delete pending[list];
        },
        arrange: function (list, items, nameOf) {
            var entry = pending[list];
            if (!entry) return items;
            var names = occurrences(items.map(typeof nameOf === 'function' ? nameOf : function (item) {
                return item;
            }));
            return mergeEditedOrder(occurrences(entry.order), names).map(function (name) {
                return items[names.indexOf(name)];
            });
        }
    };
}

// names with each one numbered by its occurrence, so a name listed more than
// once is matched by occurrence: the first in the dragged order is config.py's
// first, and so on.
function occurrences(names) {
    var seen = Object.create(null);
    return names.map(function (name) {
        var key = String(name);
        seen[key] = (seen[key] || 0) + 1;
        return key + '\u0000' + seen[key];
    });
}

// The order to draw rows in: shown (the order on the tab, which the user
// changed) with the rows config.py no longer has left out, and any row it
// newly has added where config.py puts it.
function mergeEditedOrder(shown, configured) {
    shown = Array.isArray(shown) ? shown : [];
    configured = Array.isArray(configured) ? configured : [];
    var order = shown.filter(function (item, index) {
        return configured.indexOf(item) !== -1 && shown.indexOf(item) === index;
    });
    configured.forEach(function (item, index) {
        if (order.indexOf(item) !== -1) return;
        // After the row config.py puts before it, or first.
        var position = 0;
        for (var i = index - 1; i >= 0; i--) {
            var before = order.indexOf(configured[i]);
            if (before !== -1) {
                position = before + 1;
                break;
            }
        }
        order.splice(position, 0, item);
    });
    return order;
}

if (typeof module === 'object' && module.exports) {
    module.exports = {
        createConfigEdits: createConfigEdits,
        createConfigRequests: createConfigRequests,
        createPendingOrders: createPendingOrders,
        configOutcomeUnknown: configOutcomeUnknown,
        editKeyOf: editKeyOf,
        elementFields: elementFields,
        fieldDrafts: fieldDrafts,
        mergeEditedOrder: mergeEditedOrder,
        putBackElement: putBackElement,
        rebuildRows: rebuildRows,
        restoreFieldDrafts: restoreFieldDrafts
    };
}
