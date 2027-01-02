"""
sync_common.py

Shared bits used by garmin_replace_sync.py (the unattended post-ride
script) and sync_gui.py (the desktop GUI):

  - config: defaults below, optionally overridden by sync_config.json
    sitting next to this file (the GUI's Settings dialog writes it)
  - state file: last sync run + last token check, so the GUI can show
    what happened while nobody was watching
  - notify(): ntfy push (if a topic is configured) + Windows toast
  - token health: local expiry read from the cached JWT, and a live
    check that NEVER uses the password (so it can't trigger MFA/SSO)
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import subprocess
import time
from typing import Any
LOCALAPPDATA = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "sync_config.json")

DEFAULTS: dict[str, Any] = {
    # not stored in code: see garmin_email() -- kept in the local sync_config.json
    "garmin_email": "",
    "garmin_tokenstore": r"C:\scripts\.garmin_tokens",
    "marker_file": r"C:\scripts\.zwift_online_marker",
    "zwift_activities_dir": os.path.join(LOCALAPPDATA, r"Zwift\Activities"),
    "fit_file_faker_exe": os.path.join(LOCALAPPDATA, r"Python\pythoncore-3.14-64\Scripts\fit-file-faker.exe"),
    "fit_file_faker_profile": "zwift",
    "hosts_online": r"C:\ZwiftHosts\hosts.online",
    "hosts_offline": r"C:\ZwiftHosts\hosts.offline",
    # e.g. https://ntfy.sh/my-secret-topic -- empty disables ntfy
    "ntfy_url": "",
    "windows_toast": True,
    "dark_mode": False,
    "close_to_tray": True,
    # True / False = always / never start hidden. None = not chosen yet: hidden
    # only when Windows starts the app (the auto-sync shortcut passes --tray)
    "start_in_tray": None,
    # recycle device copies (*_modified.fit) older than this many days; 0 = off
    "tidy_after_days": 30,
}

# Human-friendly labels for the GUI's settings dialog
CONFIG_LABELS = {
    "garmin_email": "Garmin email",
    "garmin_tokenstore": "Garmin token folder",
    "marker_file": "Zwift online marker file",
    "zwift_activities_dir": "Zwift Activities folder",
    "fit_file_faker_exe": "fit-file-faker.exe path",
    "fit_file_faker_profile": "fit-file-faker profile",
    "hosts_online": "hosts.online file",
    "hosts_offline": "hosts.offline file",
    "ntfy_url": "ntfy URL (blank = off)",
    "windows_toast": "Windows toast alerts",
    "dark_mode": "Dark mode",
    "close_to_tray": "Close button hides to tray",
    "start_in_tray": "Start hidden in the tray",
    "tidy_after_days": "Recycle device copies after (days, 0 = off)",
}


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
        except Exception as e:
            print(f"[config] could not read {CONFIG_FILE}: {e} -- using defaults")
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    # only persist values that differ from defaults, so default changes still flow through
    out = {k: v for k, v in cfg.items() if k in DEFAULTS and v != DEFAULTS[k]}
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)


CFG = load_config()


# ---- state file ------------------------------------------------------

def state_file() -> str:
    return os.path.join(os.path.dirname(CFG["garmin_tokenstore"].rstrip("\\/")), ".sync_state.json")


def load_state() -> dict[str, Any]:
    try:
        with open(state_file(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def update_state(**changes: Any) -> dict[str, Any]:
    st = load_state()
    st.update(changes)
    path = state_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2, default=str)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[state] could not write {path}: {e}")
    return st


def now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def record_run(result: str, message: str, **extra: Any) -> None:
    """result: ok | warn | error | unconfirmed (uploaded, but Garmin couldn't
    be asked whether it arrived). Keeps the last 30 runs."""
    entry = {"time": now_iso(), "result": result, "message": message, **extra}
    history = load_state().get("run_history", [])
    history = ([entry] + history)[:30]
    update_state(last_run=entry, run_history=history)


def record_token_check(ok: bool, message: str) -> bool:
    """Saves the result. Returns True if this is a NEW failure
    (previous check was OK or there was none) -- used to avoid
    spamming the same alert every few hours."""
    prev = load_state().get("token_check") or {}
    newly_failed = (not ok) and prev.get("ok", True)
    entry = {"time": now_iso(), "ok": ok, "message": message}
    if not ok:
        entry["failed_since"] = prev.get("failed_since") if not prev.get("ok", True) else now_iso()
    update_state(token_check=entry)
    return newly_failed


# ---- run lock + auto-sync watcher state --------------------------------

def data_dir() -> str:
    return os.path.dirname(state_file())


class FileLock:
    """Non-blocking exclusive lock on a file (Windows msvcrt). Released
    automatically by Windows if the process dies, so it can't go stale."""

    def __init__(self, name: str) -> None:
        self.path = os.path.join(data_dir(), name)
        self.fh = None

    def acquire(self) -> bool:
        import msvcrt
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            self.fh.seek(0)
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self) -> None:
        if self.fh:
            import msvcrt
            try:
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self.fh.close()
            self.fh = None


def watch_state_file() -> str:
    return os.path.join(data_dir(), ".watch_state.json")


def watch_stop_file() -> str:
    return os.path.join(data_dir(), ".watch_stop")


def watch_log_file() -> str:
    return os.path.join(data_dir(), "auto_sync.log")


def read_watch_state() -> dict[str, Any]:
    try:
        with open(watch_state_file(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def write_watch_state(**st: Any) -> None:
    st["heartbeat"] = now_iso()
    try:
        tmp = watch_state_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, default=str)
        os.replace(tmp, watch_state_file())
    except Exception:
        pass


def watcher_alive(st: dict[str, Any] | None = None) -> bool:
    st = read_watch_state() if st is None else st
    hb = st.get("heartbeat")
    try:
        age = (datetime.datetime.now() - datetime.datetime.fromisoformat(hb)).total_seconds()
    except Exception:
        return False
    return age < 90 and st.get("status") != "stopped"


def _startup_dir() -> str:
    return os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")


def startup_shortcut() -> str:
    """v1.3+: the tray app itself starts at logon and does the watching."""
    return os.path.join(_startup_dir(), "Zwift-Garmin Sync.lnk")


def legacy_startup_shortcut() -> str:
    """v1.0-1.2: a separate hidden watcher process."""
    return os.path.join(_startup_dir(), "Zwift-Garmin auto-sync.lnk")


# ---- ride sessions (which rides were online vs offline) -----------------
# The watcher records every Zwift session with its mode. Offline (zoffline)
# rides are someone else's on this PC and must never go to this Garmin
# account, so the app labels them and keeps them out of every fix.

def record_ride_session(start_iso: str | None, mode: str | None) -> None:
    if not start_iso or not mode:
        return
    sessions = load_state().get("ride_sessions", [])
    sessions = ([{"start": start_iso, "end": now_iso(), "mode": mode}] + sessions)[:300]
    update_state(ride_sessions=sessions)


def ride_mode_for(ride_mtime: float) -> str | None:
    """'online' / 'offline' if a recorded session covers this ride's file
    time (files are finalised as the ride ends), else None (unknown)."""
    for s in load_state().get("ride_sessions", []):
        try:
            start = datetime.datetime.fromisoformat(s["start"]).timestamp()
            end = datetime.datetime.fromisoformat(s["end"]).timestamp()
        except Exception:
            continue
        if start - 60 <= ride_mtime <= end + 600:
            return s.get("mode")
    return None


# ---- tidy-up ---------------------------------------------------------

def _recycle(paths: list[str]) -> None:
    """Send files to the Recycle Bin (recoverable), not a hard delete."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(None, FO_DELETE, "\0".join(paths) + "\0\0", None,
                         FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI, False, None, None)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0:
        raise OSError(f"Recycle Bin move failed (code {rc})")


def ride_files(path: str) -> list[str]:
    """A ride's original .fit plus any device copies made from it."""
    folder, name = os.path.split(path)
    prefix = os.path.splitext(name)[0].lower() + "_modified"
    copies = [n for n in os.listdir(folder) if n.lower().startswith(prefix) and n.lower().endswith(".fit")]
    return [p for p in [path] + [os.path.join(folder, n) for n in sorted(copies)] if os.path.exists(p)]


def recycle_rides(paths: list[str]) -> list[str]:
    """Moves rides (originals + device copies) to the Recycle Bin. Holds the
    sync lock, so a ride can't be removed while a sync is using it."""
    lock = FileLock(".sync.lock")
    if not lock.acquire():
        raise RuntimeError("A sync is running right now. Try again when it has finished.")
    try:
        files = [f for p in paths for f in ride_files(p)]
        if files:
            _recycle(files)
        left = [os.path.basename(f) for f in files if os.path.exists(f)]
        if left:
            raise RuntimeError("Windows didn't remove:\n" + "\n".join(left))
        return files
    finally:
        lock.release()


def tidy_candidates(days: int) -> list[str]:
    """Device copies (*_modified.fit) we no longer need. Only ever ones
    whose ORIGINAL ride file still exists (a device copy can always be
    rebuilt from it): junk *_modified_modified.fit at any age, and normal
    device copies older than `days` (0 = only the junk)."""
    folder = CFG["zwift_activities_dir"]
    if not os.path.isdir(folder):
        return []
    cutoff = time.time() - days * 86400
    out = []
    for name in os.listdir(folder):
        low = name.lower()
        if not low.endswith(".fit") or "_modified" not in low:
            continue
        stem = name[:-4]
        original = stem.split("_modified")[0] + ".fit"
        if not os.path.exists(os.path.join(folder, original)):
            continue
        path = os.path.join(folder, name)
        junk = low.count("_modified") > 1
        if junk or (days > 0 and os.path.getmtime(path) < cutoff):
            out.append(path)
    return sorted(out)


def tidy_device_copies(days: int) -> list[str]:
    files = tidy_candidates(days)
    if files:
        _recycle(files)
    return files


def touch_marker() -> None:
    marker = CFG["marker_file"]
    try:
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "a"):
            pass
        os.utime(marker, None)
    except Exception as e:
        print(f"[marker] could not touch {marker}: {e}")


# ---- notifications ---------------------------------------------------

APP_ID = "ZwiftGarminSync.App"  # same id the GUI uses for its taskbar identity
APP_NAME = "Zwift → Garmin Sync"
ICON_PNG = os.path.join(HERE, "sync_icon.png")
_POWERSHELL_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"


def register_toast_app() -> bool:
    """Registers our own app name + bike icon for toasts, per user
    (HKCU\\Software\\Classes\\AppUserModelId\\ZwiftGarminSync.App -- no
    admin). Without it Windows labels the toast 'Windows PowerShell'."""
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP_ID}") as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            if os.path.exists(ICON_PNG):
                winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, ICON_PNG)
        return True
    except Exception as e:
        print(f"[notify] could not register toast app id: {e}")
        return False


def _toast(title: str, message: str) -> None:
    def esc(s: str) -> str:
        return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                 .replace('"', "&quot;").replace("'", "''"))
    app_id = APP_ID if register_toast_app() else _POWERSHELL_APP_ID
    logo = ""
    if os.path.exists(ICON_PNG):
        uri = "file:///" + ICON_PNG.replace("\\", "/")
        logo = f'<image placement="appLogoOverride" src="{esc(uri)}"/>'
    ps = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text>{esc(title)}</text><text>{esc(message)}</text>{logo}</binding></visual></toast>')
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{esc(app_id)}').Show([Windows.UI.Notifications.ToastNotification]::new($xml))
"""
    r = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "toast failed").strip().splitlines()[-1])


def notify(message: str, title: str = "Zwift → Garmin sync") -> None:
    if CFG.get("windows_toast"):
        try:
            _toast(title, message)
        except Exception as e:
            print(f"[notify] toast failed: {e}")
    send_ntfy(message, title)


def send_ntfy(message: str, title: str = "Zwift → Garmin sync") -> bool:
    """Phone push via ntfy (https://ntfy.sh/<secret topic>). Failures go
    out as high priority with a warning icon; everything else is normal."""
    url = (CFG.get("ntfy_url") or "").strip()
    if not url or "YOUR_TOPIC" in url:
        return False
    bad = any(w in message.lower() for w in ("fail", "urgent", "error", "expired", "rejected"))
    try:
        import urllib.request
        headers = {
            "Title": title.replace("→", "->").encode("ascii", "ignore").decode(),
            "Priority": "high" if bad else "default",
            "Tags": "warning" if bad else "bicyclist",
        }
        req = urllib.request.Request(url, data=message.encode("utf-8"), headers=headers)
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        print(f"[notify] ntfy failed: {e}")
        return False


# ---- matching rides with Garmin, and checking an upload arrived --------

MATCH_TOLERANCE_SEC = 180     # how close Garmin's start time must be to the local file's
CONFIRM_ATTEMPTS = 10         # Garmin takes a moment to process an upload
CONFIRM_INTERVAL_SEC = 20     # ~3 minutes total before giving up


def matching_rides(activities: list[dict[str, Any]] | None,
                   ride_start: datetime.datetime) -> list[dict[str, Any]]:
    """The cycling activities that started when this ride did."""
    out = []
    for act in activities or []:
        try:
            start = datetime.datetime.strptime(act.get("startTimeGMT") or "", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        type_key = (act.get("activityType") or {}).get("typeKey", "")
        if (abs((start - ride_start).total_seconds()) <= MATCH_TOLERANCE_SEC
                and ("cycling" in type_key or "virtual_ride" in type_key)):
            out.append(act)
    return out


def is_zwift_copy(act: dict[str, Any]) -> bool:
    return str(act.get("manufacturer") or "").upper() == "ZWIFT"


def confirm_upload(garmin: Any, ride_start: datetime.datetime | None, search_limit: int = 20,
                   attempts: int = CONFIRM_ATTEMPTS) -> tuple[str, str | None]:
    """Looks for the device copy on Garmin after an upload. Read-only.

    Returns ("found", activity id), ("missing", None) if Garmin answered and
    the ride isn't there, or ("unknown", None) if Garmin couldn't be asked."""
    if ride_start is None:
        return "unknown", None
    answered = False
    for attempt in range(1, attempts + 1):
        try:
            acts = matching_rides(garmin.get_activities(0, search_limit), ride_start)
            answered = True
            for act in acts:
                if not is_zwift_copy(act):
                    return "found", str(act["activityId"])
            print(f"[verify] attempt {attempt}/{attempts}: not on Garmin yet")
        except Exception as e:
            answered = False  # only the latest answer counts
            print(f"[verify] attempt {attempt}/{attempts}: couldn't ask Garmin ({e})")
        if attempt < attempts:
            time.sleep(CONFIRM_INTERVAL_SEC)
    return ("missing" if answered else "unknown"), None


# ---- Garmin token health ---------------------------------------------

def token_file() -> str:
    return os.path.join(CFG["garmin_tokenstore"], "garmin_tokens.json")


def local_token_info() -> dict[str, Any]:
    """Reads the cached token file without any network call.
    The access token is a JWT (~1 day life) that garminconnect refreshes
    automatically with the refresh token; the refresh token itself is
    opaque, so its expiry can only be learned by using it (live check)."""
    path = token_file()
    if not os.path.exists(path):
        return {"exists": False}
    info: dict[str, Any] = {"exists": True, "saved": datetime.datetime.fromtimestamp(os.path.getmtime(path))}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        info["has_refresh"] = bool(data.get("di_refresh_token"))
        parts = (data.get("di_token") or "").split(".")
        if len(parts) == 3:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            if "exp" in claims:
                info["access_expires"] = datetime.datetime.fromtimestamp(claims["exp"])
            if "iat" in claims:
                info["issued"] = datetime.datetime.fromtimestamp(claims["iat"])
    except Exception as e:
        info["error"] = f"unreadable token file: {e}"
    return info


def live_token_check() -> tuple[bool, str]:
    """Logs in from the cached tokens ONLY (no password => no SSO, no
    MFA prompt). A successful check also refreshes + re-saves the
    tokens, which keeps the refresh token from going stale."""
    from garminconnect import (Garmin, GarminConnectAuthenticationError,
                               GarminConnectTooManyRequestsError)

    if not os.path.exists(token_file()):
        return False, "No cached Garmin tokens — log in to create them."
    try:
        g = Garmin()
        g.login(tokenstore=CFG["garmin_tokenstore"])
        # make sure refreshed tokens are written back
        try:
            g.client.dump(CFG["garmin_tokenstore"])
        except Exception:
            pass
        name = None
        try:
            name = g.get_full_name()
        except Exception:
            pass
        return True, f"Tokens valid{f' (signed in as {name})' if name else ''}."
    except GarminConnectAuthenticationError as e:
        return False, f"Garmin rejected the saved tokens — re-login needed. ({str(e).splitlines()[0]})"
    except GarminConnectTooManyRequestsError:
        return False, "Garmin is rate-limiting logins (429). Wait a few minutes and retry."
    except Exception as e:
        msg = str(e).splitlines()[0] if str(e) else type(e).__name__
        return False, f"Token check failed: {msg}"


def garmin_email() -> str:
    """The Garmin login email, from (in order) sync_config.json, the
    GARMIN_EMAIL env var, or the username saved alongside the password in
    Windows Credential Manager. Found that last way, it's cached into
    sync_config.json (which is git-ignored) so it never lives in code."""
    email = str(CFG.get("garmin_email") or "").strip() or os.environ.get("GARMIN_EMAIL", "").strip()
    if not email:
        try:
            import keyring
            cred = keyring.get_credential("garmin", None)
            email = (cred.username or "").strip() if cred else ""
        except Exception:
            email = ""
        if email:
            CFG["garmin_email"] = email
            try:
                save_config(CFG)
            except Exception as e:
                print(f"[config] could not save email: {e}")
    return email


def get_saved_password() -> str | None:
    import keyring
    email = garmin_email()
    return keyring.get_password("garmin", email) if email else None


def save_password(pw: str, email: str | None = None) -> None:
    import keyring
    email = (email or garmin_email()).strip()
    if not email:
        raise RuntimeError("Set your Garmin email first.")
    keyring.set_password("garmin", email, pw)


# ---- Zwift side ------------------------------------------------------

LIVE_HOSTS = r"C:\Windows\System32\drivers\etc\hosts"


def zwift_mode() -> str:
    """'online' | 'offline' | 'unknown' -- by comparing the live hosts
    file with the two copies the .bat switchers use. A PC with neither
    copy was never set up for offline rides, so it's online, unless its
    hosts file redirects Zwift anyway."""
    try:
        with open(LIVE_HOSTS, "rb") as f:
            cur = f.read().strip()
        if not any(os.path.exists(CFG[f"hosts_{m}"]) for m in ("online", "offline")):
            active = [line.split(b"#")[0].lower() for line in cur.splitlines()]
            return "unknown" if any(b"zwift" in line for line in active) else "online"
        for mode in ("online", "offline"):
            p = CFG[f"hosts_{mode}"]
            if os.path.exists(p):
                with open(p, "rb") as f:
                    if f.read().strip() == cur:
                        return mode
    except Exception:
        pass
    return "unknown"


def switch_zwift_mode(target: str) -> tuple[bool, str]:
    """Flip Zwift between 'online' and 'offline'. Writing the hosts file
    needs admin, so this triggers a UAC prompt. Runs zwift-online.bat /
    zwift-offline.bat from this folder if present (same as before);
    otherwise does the same steps itself: close Zwift, copy the hosts
    file, flush DNS. Switching to online also touches the online marker
    so the post-ride sync only looks at rides from now on."""
    assert target in ("online", "offline")
    if not os.path.exists(CFG[f"hosts_{target}"]):  # check first: the switch closes Zwift
        return False, f"{CFG[f'hosts_{target}']} doesn't exist, so this PC isn't set up to switch Zwift to {target}."
    bat = os.path.join(HERE, f"zwift-{target}.bat")
    if os.path.exists(bat):
        inner = f'/c "{bat}"'
    else:
        src = CFG[f"hosts_{target}"]
        inner = (f'/c taskkill /F /IM ZwiftLauncher.exe & taskkill /F /IM ZwiftApp.exe & '
                 f'copy /Y "{src}" C:\\Windows\\System32\\drivers\\etc\\hosts & ipconfig /flushdns')
    ps = ("Start-Process -FilePath cmd.exe -ArgumentList '" + inner.replace("'", "''") +
          "' -Verb RunAs -Wait -WindowStyle Hidden")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, text=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        err = (r.stderr or "").strip().splitlines()
        if any("canceled by the user" in l.lower() for l in err):
            return False, "Cancelled at the Windows admin (UAC) prompt."
        return False, err[0] if err else f"Switch failed (exit {r.returncode})."
    if target == "online":
        try:
            marker = CFG["marker_file"]
            os.makedirs(os.path.dirname(marker), exist_ok=True)
            with open(marker, "a"):
                pass
            os.utime(marker, None)
        except Exception as e:
            print(f"[mode] could not touch marker: {e}")
    now = zwift_mode()
    if now != target:
        return False, f"Ran the switch, but the hosts file now reads as '{now}'."
    return True, f"Zwift switched to {target.upper()} mode."


def zwift_running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ZwiftApp.exe", "/NH"],
                             capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return "ZwiftApp.exe" in out
    except Exception:
        return False


def local_rides(days: int = 30) -> list[dict[str, Any]]:
    """Original Zwift .fit files from the last N days, newest first."""
    import fitparse

    folder = CFG["zwift_activities_dir"]
    if not os.path.isdir(folder):
        return []
    cutoff = time.time() - days * 86400
    rides = []
    for name in os.listdir(folder):
        low = name.lower()
        if not low.endswith(".fit") or low.endswith("_modified.fit") or low.startswith("inprogressactivity"):
            continue
        path = os.path.join(folder, name)
        mtime = os.path.getmtime(path)
        if mtime < cutoff or os.path.getsize(path) < 1024:  # skip empty/aborted rides
            continue
        start = None
        try:
            for rec in fitparse.FitFile(path).get_messages("session"):
                v = rec.get_value("start_time")
                if v:
                    start = v
                    break
        except Exception:
            pass
        base, ext = os.path.splitext(path)
        rides.append({
            "path": path,
            "name": name,
            "mtime": mtime,
            "start_utc": start,  # naive UTC datetime from the FIT file
            "faked": os.path.exists(f"{base}_modified{ext}"),
            "mode": ride_mode_for(mtime),  # online / offline / None if not recorded
        })
    rides.sort(key=lambda r: r["mtime"], reverse=True)
    return rides
