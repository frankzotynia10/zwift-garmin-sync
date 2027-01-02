# Zwift → Garmin Sync

After an online Zwift ride, `garmin_replace_sync.py` deletes the copy Zwift auto-uploaded to Garmin Connect and uploads a device-spoofed copy of the ride in its place, so the ride counts toward Garmin challenges and badges.

**Offline rides are never synced.** Rides recorded while Zwift is in offline mode belong to someone else on this PC. The app labels them "Offline ride — not synced (by design)" and never uploads, fixes or retries them.

![The app in dark mode](docs/screenshot-dark.png)

<details>
<summary>Light mode</summary>

![The app in light mode](docs/screenshot-light.png)

</details>

## Desktop app: `sync_gui.pyw`

Double-click it, or run `pythonw sync_gui.pyw`. The version number is in the title bar and the bottom-right corner.

**Tray:** the bike icon sits in the system tray while the app runs. Closing the window hides it to the tray, where it keeps checking your Garmin login every hour and runs auto-sync. You can turn this off in Settings with "Close button hides to tray". If the login fails, the icon gets a red **!** badge. Click the icon to open the window. Right-click it for Check Garmin login now, **Fix rides not in sync…**, Check for updates, or **Quit** (the only way to close the app fully; it asks first if auto-sync is on). Opening the app again while it's in the tray brings the existing window back instead of starting a second copy. **Start hidden in the tray** (bottom-left of the window, also in Settings) controls how it opens: ticked, it always starts in the tray; unticked, the window always opens, including when auto-sync starts it with Windows. Until you change it, only the Windows startup is hidden. The tray needs `pystray` and `Pillow`; if they're missing, the app offers to install them.

| Panel | What it shows |
|---|---|
| **Garmin login** | Whether the saved tokens still work. It checks them live but never uses your password, so it can't trigger MFA. **Re-login to Garmin…** logs in from scratch with your saved password (or one you type in) and pops up a box for the MFA code. After a successful re-login, the app compares your rides and offers to fix any that were missed while the login was broken. |
| **Zwift** | Online or offline mode, read from the hosts file, and whether Zwift is running. **Switch to OFFLINE / ONLINE** flips the mode in one click. Windows asks for admin permission because it edits the hosts file, and Zwift is closed if it's running. A PC without the `hosts.online` / `hosts.offline` copies counts as online. |
| **Auto-sync** (Zwift panel) | **Auto-sync: ON** makes the app start when you log on to Windows (a Startup-folder shortcut, no admin needed) and watch Zwift. When Zwift closes after an **online** ride, it runs the sync. Offline rides are logged as "not synced" and left alone. **Auto-sync log** shows the log (`auto_sync.log` next to the token folder). A run lock means only one sync runs at a time, so the AHK hotkey can stay. |
| **Last sync run** | The result of the last unattended run. It says Success only once the device copy is found on Garmin. **History** lists the last 30 runs, and **Run sync now…** runs the sync by hand. |
| **Rides — last 30 days** | Each local `.fit` file matched against Garmin. The summary line counts each kind. See the table below. Select rows (Ctrl/Shift-click) and click **Fix selected…**, or **Delete…** (or the Delete key) to move the ride's local file and its device copies to the Recycle Bin after a confirmation. Deleting never touches Garmin Connect. If rides need fixing while the app is in the tray, you get one reminder a day. |
| **Check for updates** | Pulls the latest version from GitHub (`C:\scripts` must be a git checkout) and restarts the app. The button changes to **⬆ Update available (n)** when there's something new. It only fast-forwards, so if files were edited on the PC it stops and tells you instead of overwriting them. |
| **☾ Dark mode** | Switches between light and dark themes. |
| **Settings…** | Paths, Windows toasts, close-to-tray, start in the tray, and how old device copies must be before tidy-up. Also **📱 Phone alerts…** and **Tidy up now**. Saved to `sync_config.json`, which the sync script also reads. |

### Ride statuses

| Status | Meaning | Fix selected… does |
|---|---|---|
| ✔ On Garmin / In sync | The device copy is on Garmin. | — |
| ⚠ Zwift's copy — not replaced yet | Only Zwift's upload is on Garmin. | Replaces it with the device copy (same safe steps as auto-sync). |
| ⚠ Duplicate | Both Zwift's copy and the device copy are on Garmin. | Deletes Zwift's copy and keeps the device copy. |
| ⚠ N device copies | More than one device copy. | Nothing; delete the extra in Garmin Connect. |
| ✖ MISSING / Online ride, not on Garmin | An online ride with nothing on Garmin. | Uploads the device copy. |
| Offline ride — not synced (by design) | Ridden in offline mode. | Never touched. |
| Not on Garmin — probably an offline ride | From before ride modes were recorded. | Uploads only if you confirm it's your ride (default No). |

## Alerts

- **Windows toast** with the bike icon, from the hourly login check or when the post-ride sync fails or the uploaded ride never shows up on Garmin.
- **Phone push (ntfy).** In Settings → **📱 Phone alerts…**, install the free ntfy app, scan the QR code (or type the topic), and click **Save & send test**. The topic name is random, so only someone who knows it can read the alerts. Failures arrive as high priority. The QR code needs `qrcode`; the dialog offers to install it.
- The Garmin card turns red and says when the failures started.

Each failure alerts once, then at most once a day until it's fixed.

## Tidy-up

Each time the sync runs, fit-file-faker leaves a `*_modified.fit` device copy next to the ride. Once a day the app moves device copies older than 30 days (configurable) to the **Recycle Bin**, so they can be restored. It only removes a copy when the original ride file is still there. It also clears out broken `_modified_modified` files. **Tidy up now** in Settings runs it on demand.

## Upgrading from v1.2

Nothing to do: click **Update**. If auto-sync was on, the old separate watcher is stopped and its Startup shortcut is replaced by the tray app's own. The old `GarminTokenCheck` scheduled task is removed, because the tray app does the hourly check now.

## Files

- `garmin_replace_sync.py`: the post-ride sync. It skips `*_modified.fit` and `inProgressActivity.fit`, and never deletes a ride that is already a device copy on Garmin. `--fit <file>` replaces one specific ride, and `--quiet` turns off alerts. A login failure (e.g. MFA needed) is caught and alerted, and the Zwift copy is left untouched. After uploading, it looks for the device copy on Garmin for about 3 minutes and alerts you if the ride never shows up.
- `sync_common.py`: shared config, state (`.sync_state.json` next to the token folder), alerts, token checks and tidy-up.
- `sync_gui.pyw`: the app.
- `sync_icon.ico` / `sync_icon.png`: the app's icon. Keep them next to `sync_gui.pyw`.

Requires `pip install garminconnect fitparse keyring`, plus `pystray pillow` for the tray icon and `qrcode` for the phone-alerts QR code (the app can install those for you).
