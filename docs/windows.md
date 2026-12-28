# Windows

[Back to the README](../README.md)

The Windows executable does not require Python, Git, or Command Prompt.

It includes every feature except the optional [Apprise](notifications.md#apprise) notifier.
All the other notification providers work. To use Apprise on Windows, run the
miner from a [source checkout](../README.md#source-checkout-quick-start) or Docker.

## Standard vs. portable

Two distributions are published on every release, identical in features and
differing only in where they keep configuration, Twitch login cookies,
analytics, and logs:

- **Standard** (`TwitchChannelPointsMiner-<version>-Setup.exe`, recommended):
  an installer that stores your data in your Windows user profile
  (`%LOCALAPPDATA%\TwitchChannelPointsMiner`), separate from the installed
  program. Reinstalling, updating, or uninstalling the app never touches it.
- **Portable** (`TwitchChannelPointsMiner-Portable-<version>.zip`): no
  installation - keeps everything beside the executable, so the whole folder
  can be moved, copied, or run from removable media. Keep its folder private,
  since it contains your Twitch login and saved session.

If you already used an older release (which always behaved like the portable
build, even when installed) and switch to the Standard installer, the app
detects your existing configuration, cookies, and analytics beside the old
executable on its first run, moves them into the new location automatically,
and shows a one-time confirmation dialog. Your original files are archived
untouched in a `config-legacy` folder next to where the old executable was,
so nothing is lost; this only happens once.

## Install the Windows executable

1. Open the project's
   [Releases page](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/releases)
   and select the newest release.
2. Under **Assets**, download `TwitchChannelPointsMiner-<version>-Setup.exe`
   for the Standard installer (recommended), or
   `TwitchChannelPointsMiner-Portable-<version>.zip` for the portable build.
   Do not download **Source code**.
   - **Installer:** run the downloaded `.exe`. For a new setup, **Prefill a
     new configuration** lets you enter your Twitch username and a
     comma-separated list of channels. You can also enter them in the app.
   - **Portable:** open your **Downloads** folder, right-click the ZIP file,
     select **Extract All...**, choose a permanent location you can easily
     find (such as `Documents\TwitchChannelPointsMiner`), and select
     **Extract**. Do not run the program from inside the ZIP file.
3. Launch the app (the installer offers to do this automatically; for the
   portable build, open the extracted folder and double-click
   `TwitchChannelPointsMiner-Portable.exe`).

Only download the executable from the project's official Releases page. If
Microsoft Defender SmartScreen appears, check that the publisher warning names
the file you downloaded and that you used the link above. Then select
**More info** followed by **Run anyway**. If the file came from anywhere else,
delete it instead.

## Set up your account

1. **Choose the account.** If you see **Welcome!**, enter the Twitch username
   you want to sign in as and click **Start mining**. If you already supplied
   a username in the installer or an existing configuration, the miner starts
   automatically.
2. **Sign in to Twitch.** If **Sign in to Twitch** appears, click **Copy code**
   and **Open twitch.tv/activate**. Check that your browser is signed in to
   the account from step 1, then enter the code. You can also find the link
   and code on the **Console** tab.
3. **Choose channels.** Open **Dashboard → Config**. If you see **Dashboard
   is turned off**, click **Enable dashboard** and restart the app first.
   Under **Configured streamers**, remove any sample entries, then enter
   one channel's username and click **Add streamer**. Repeat for each
   channel you want to add. Use **Configure** beside a channel to review
   its [prediction settings](predictions.md).

If the dashboard asks for credentials, use your Twitch username and the
**dashboard password** from `ANALYTICS_CONFIG` in `config.py`. To find the
file in either build, choose **Settings → Open config folder**. The dashboard
password is separate from your Twitch password. You can use Notepad to edit
settings in `config.py` that the dashboard doesn't cover.

Each settings section has its own **Save** button. Adding or removing a
streamer or category saves the change immediately, and the miner picks it up
automatically. For settings that require a restart, use **Restart now** at
the bottom of **Config**. See [the dashboard guide](analytics.md) for
per-channel settings and [configuration](configuration.md) for file options.

## Start the miner

On later launches the miner starts with the saved username. Watch its progress
on **Dashboard** or check **Console** for startup errors. **Open in browser**
opens the dashboard in your default browser.

By default, closing the window minimizes the app to the system tray and mining
continues. To stop it, right-click the tray icon and choose **Quit**. You can
choose **Quit the app** in **Settings** to stop mining when you close the
window. If there's no system tray and the miner is running, the app asks
**Stop mining?** when you close the window. Confirm to quit or choose **Cancel**
to keep mining.

The [build you chose](#standard-vs-portable) determines where the app saves
settings, login sessions and logs:

- **Standard:** in your Windows user profile
  (`%LOCALAPPDATA%\TwitchChannelPointsMiner`), independent of the installed
  program's location.
- **Portable:** in folders beside the executable. Do not move the executable
  by itself after setup; move the entire `TwitchChannelPointsMiner` folder if
  you want it in a different location.

## Update the miner

- **Standard:** download and run the newest `-Setup.exe` from the
  [Releases page](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/releases)
  and follow its prompts; it updates the installed program in place. Your
  configuration and login data live outside the install directory and are
  never affected.
- **Portable:**
  1. Stop the running miner.
  2. Download and extract the newest portable ZIP as described above.
  3. Copy the new `TwitchChannelPointsMiner-Portable.exe` into your existing
     miner folder.
  4. When Windows asks, choose **Replace the file in the destination**.
  5. Start the miner normally. Your existing configuration and login data
     remain in place.

## Nightly build

A nightly build is an automatic build of the newest code on the `master`
branch, made once a day when something has been merged since the last build.
Use it to try a fix before it is released. Only the portable build is
published this way; there is no nightly installer.

1. Download `TwitchChannelPointsMiner-Portable-nightly.zip` from the
   [nightly release page](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/releases/tag/nightly).
   If the page says a new nightly build is being published, wait until that
   note is gone.
2. Extract it into a **new folder**, not the folder of the miner you already
   use.
3. To keep your settings, copy the `config`, `cookies` and `analytics` folders
   of your current miner into the new folder. They are beside the portable
   executable, or in `%LOCALAPPDATA%\TwitchChannelPointsMiner` when you used
   the installer. Leave the originals where they are.
4. Stop your normal miner, then start `TwitchChannelPointsMiner-Portable.exe`
   from the new folder. Don't run both for the same Twitch account at once.

Keep these in mind:

- **It is not a release.** It passed the automated tests, but nobody has tried
  it against Twitch. Expect bugs.
- **Keep it separate.** A newer build can upgrade your configuration and
  analytics files to a format the latest release can't read. Working on copies
  means you can go back by starting your normal miner again.
- **It doesn't update itself.** Download the ZIP again to get the next nightly
  build. Once the fix you were waiting for is released, the nightly build
  reports the release as an update.
- **Know which build you run.** The window title and the analytics page show a
  version such as `3.22.0+nightly.20261119.795629a`: the release it builds on,
  the build date, and the commit. Include it when you report a problem.

## Windows troubleshooting

- **The desktop window never appears, or a console window flashes and
  closes:** The executable needs the Microsoft Edge WebView2 runtime, which
  ships with Windows 11 and most up-to-date Windows 10 installs. If it's
  missing, install the
  [Evergreen WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)
  and run the executable again.
- **The Dashboard tab shows "The dashboard isn't available yet":** Check the
  Console tab for the reason. Analytics may still be starting up, or
  `enable_analytics` may be set to `False` in `config\config.py`.
- **Windows says it cannot find the configuration (portable build only):**
  Right-click the downloaded ZIP and use **Extract All...** before running the
  executable.
- **"Notifications to apprise are failing: The Windows executable does not
  include Apprise":** The executable cannot send through Apprise. Remove
  `apprise=Apprise(...)` from `MINER_CONFIG["logger_settings"]` and use a
  built-in provider such as Discord, Telegram or ntfy, or see
  [Apprise](notifications.md#apprise) for the setups that include it.
- **Emoji or symbols look broken:** In `config.py`, use
  `LoggerSettings(emoji=False)` in `MINER_CONFIG["logger_settings"]`. See
  [LoggerSettings](settings.md#loggersettings) for the complete example.
- **The miner closes or reports an error after setup:** Check the Console tab,
  or use the desktop window's **Open logs folder** button (or open
  `%LOCALAPPDATA%\TwitchChannelPointsMiner\logs` for a Standard install, or
  the `logs` folder beside the executable for a portable one) and check the
  newest log file. Remove account names, cookies, tokens, and passwords
  before sharing a log in a bug report.

Developers who want to create the executable from source can use the
[Windows build guide](../BUILD.md#windows-executable).
