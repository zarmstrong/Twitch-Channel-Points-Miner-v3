# AGENTS.md: the miner package

Read the root [AGENTS.md](../AGENTS.md) first. This file covers what is easy to get wrong inside `TwitchChannelPointsMiner/`.

## Threads and shared state

The miner runs many threads against the same objects: the main loop in `TwitchChannelPointsMiner.run()`, the minute watcher (`Twitch.send_minute_watched_events()`), campaign sync, the Drop badge catalog, category discovery, one thread per PubSub websocket plus its ping thread, one IRC thread per joined chat, the config watcher in `runner.py`, the analytics server, the finished Drops saver (started on the first drop recorded finished, see `TwitchChannelPointsMiner._finished_drops_changed`), and short-lived drop claim threads (one per PubSub `drop-claim` event, and one when a drop reaches 100%). Start a claim thread through `Twitch.__start_drop_claim_thread`, so shutdown knows of it: `stop_drop_claim_workers()` stops new claim work as soon as the miner stops, and `__stop_workers_now` waits for the claim threads with `join_drop_claim_workers()` before it stops the History journal. A requested restart skips that shutdown, so `runner.py` waits for them before it stops History, and an authentication restart calls `stop_drop_claim_workers()` itself. `drop_claim_threads_lock` is a leaf lock: nothing else is taken while it is held.

- `miner.streamers`, `miner.original_streamers` and `WebSocketsPool.ws` are shared by reference. They are `CopyOnWriteList`s (`classes/CopyOnWriteList.py`): each write swaps in a new tuple, so a loop over one keeps the version it started with. Retirement and config reloads change the two streamer lists under `config_reload_lock` (an `RLock`), and the pool changes `ws` under its own `topic_lock`. Other threads read all three without a lock.
  - Take `snapshot()` or `list(...)` once before indexing by position, and re-check that an item is still present before acting on it.
  - Change them in place (`[:] =`, `append`, item assignment). Never rebind the attribute: the websocket pool and each websocket hold the same `streamers` list.
  - They don't support `+`, `copy.deepcopy` or pickling. Use `list(...)` first.
- `streamers` and `original_streamers` are parallel lists. Read them as pairs only while holding `config_reload_lock`.
- Shutdown, scheduled category refreshes and every reload wait for `config_reload_lock`, so code that retires streamers takes it through `_config_reload_locked(miner)` and stops their chats with `_retire_chat_after_unlock(miner, streamer)`: `Streamer.retire_chat` can wait seconds per chat, so under the lock the chat is only marked retired (`Streamer.mark_chat_retired`) and that chat object, not the streamer, is queued in `miner.chats_to_retire`; it is stopped (`stop_retired_chat`) once the lock is released and stays queued until it has stopped, so shutdown also stops the ones a reload is still stopping, and a streamer added back meanwhile keeps its new chat. A config reload that turns Followers on builds the new channels (Twitch requests) without the lock, tracks them under it only if the switch is still on from that reload, and checks them online after releasing it.
- Locks and fields that tests may not set up are read with `getattr(self, "name", default)`, and some locks are created lazily, because many tests build `Twitch` with `object.__new__` and skip `__init__`. Follow that pattern when you add state that other code reads.
- Every new attribute on a class with `__slots__` needs a slot entry.
- Quest (reward campaign) state in `classes/Twitch.py` has a fixed lock order: `watch_reward_claim_pass_lock`, then the claim lock, then `drop_report_order_lock`, then `drops_report_file_lock`, then `watch_reward_lock`, then `analytics_mutex`, then `DROPS_FILE_MUTEX` (`classes/Settings.py`, innermost: held only while `drops_by_category.json` is replaced, or read by code that doesn't hold `drops_report_file_lock`, never across a request). `drops_report_file_lock` is held across each read-modify-write of `drops_by_category.json`, so two writers never lose each other's row. A row is stored in memory before it is written to the file, and the write takes the drop's row from memory under that lock, so the file keeps what memory holds even when two writes of a drop reach the file in the other order. The exception is the reconcile of awarded inventory rewards (`__reconcile_awarded_game_event_drops`), which marks rows captured in the file only: it matches rewards by name, and memory feeds the session and daily reports. The drop's next write puts memory's row back in the file, as before #392. Which of them is newer is for the callers to decide: the order they read the drop in doesn't say. The other exception is that a row captured in this session (a claim Twitch accepted, or a quest row finished as earned; not a row captured by its minutes alone) is never replaced in memory by a row of the same drop with another status (`drop_report_captured_keys`); so is a captured row restored from an earlier session, unless it is a quest repeat's (repeat numbers start over after a restart), still awaits its claim, or has no drop ID (`__restored_row_is_kept`). `analytics_mutex` guards only the in-memory report (`drop_report_state`) and is never held across disk I/O: the main loop reads that report every pass. `now_watching.json` has its own `now_watching_file_lock`. Hold `watch_reward_lock` only for short reads and updates of the stored records, never across a request or a disk write: the claim thread and the main loop take it to see what is due. A report row is decided, recorded and written under `drop_report_order_lock`, and anything that changes what that decision reads (a listing storing a record or its word on a quest, an accepted claim) takes that lock first.
- Results that must not leak between threads, such as the latest Drops dashboard outcome, are thread-local (`_drops_dashboard_state` in `classes/Twitch.py`).
- Frequent Twitch HTTP requests (GQL, minute-watched events, Helix) go through `HttpSession.get` / `HttpSession.post` in `classes/HttpSession.py`. Each thread keeps one pooled `requests.Session` per host that never stores cookies and is replaced after that host goes `IDLE_SECONDS` without a request. Tests patch `HttpSession.get` / `post`, not `requests.get` / `post`, which those paths no longer call.
- Other shared containers can be held by several objects. For example, the miner, the websocket pool and every websocket hold the same `events_predictions` dict. Keep such a container the same object and change it in place. Replacing it would leave the other holders with the old one.

## Configuration files

`config.py` is the user's own Python file. Never rewrite it wholesale.

- `config_editor.py` changes one node at a time: it finds the node with `ast` and splices bytes into the file, keeping the user's comments and formatting. `ast` column offsets are UTF-8 byte offsets, so work on `source.encode("utf-8")` (see `_byte_offset` and `_insert_config_item`), and split lines only on `\n`, `\r\n` and `\r`.
- Writes go through a temporary file and `os.replace`, with an in-place fallback for Docker bind mounts that reject the replace (`EBUSY`).
- `config_migration.py` upgrades older files to `CONFIG_VERSION`. Each migration keeps a `config.py.v<N>.bak` backup with the miner password removed, and re-parses its output before writing. A change to a config default usually needs a matching migration and a test in `tests/test_config_migration.py`.
- The runner's late-import repair (`_save_late_import_repair` in `runner.py`) also writes through `write_config`, but keeps `config.py.late-imports.bak` instead of a versioned backup, never writes in place (`in_place=False`), and brings a `config.py.v<CONFIG_VERSION>.bak` that held the replaced text up to date (`update_current_version_backup`). When that update fails the backup is kept, and `migrate_config` replaces a versioned backup that holds exactly the late-imports backup's text.
- Settings the dashboard manages without code edits live in the web-config overrides file next to `config.py` (`_overrides_path`).

## Dashboard authentication

`classes/AnalyticsServer.py` serves the dashboard and its Config tab.

- `require_authentication()` guards every route except an allowlist of static asset extensions and `/miner-instance`, which returns only the process's instance ID (already in the `X-Miner-Instance` header of every response) for the restart probe. Page templates in the same folder still go through it. The Host check against DNS rebinding runs before both exemptions.
- The Config tab needs a configured analytics password. Without one, `/config` routes are refused.
- The Windows desktop app passes a per-process token in `TCPM_SHELL_ANALYTICS_TOKEN` (`SHELL_BYPASS_TOKEN_ENV_VAR`). The server exchanges it for a cookie so the embedded window skips the Basic Auth prompt. Compare secrets with `_secret_matches()` in the same file. It runs `secrets.compare_digest` on UTF-8 bytes; calling `compare_digest` on `str` values raises `TypeError` for non-ASCII text and turns a login into an HTTP 500.
- Any new route that reads account data or changes the config must stay behind these checks.

## Secrets

- Never log tokens, passwords, cookie contents, webhook URLs or full request URLs. Notifier failures go through `format_request_failure()` in `classes/NotificationError.py`, which describes the failure without the URL.
- Login sessions are saved as JSON in `cookies/<username>.pkl` (`<username>-android.pkl` for the Android login). The `.pkl` name is historical: older pickled files are read with a restricted unpickler only to migrate them to JSON. Treat those files as credentials.
- Examples and docs use placeholders only.

## Notifiers

Each provider in `classes/` implements `send(message, event)` and returns a `(success, reason)` tuple: `(False, reason)` instead of raising. Multi-part messages go through `send_parts()`. The dashboard's notifier forms and test button read the metadata at the top of `config_editor.py`. Keep it in step when a constructor argument becomes required. See the root AGENTS.md for the `skip_<provider>` rule.

## Tests and docs

Tests live in [tests/](../tests/AGENTS.md). User docs are in [docs/](../docs/) and the [README](../README.md). Update them when you change behaviour users can see.
