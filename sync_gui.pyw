"""
sync_gui.pyw -- desktop app for the Zwift -> Garmin replace-sync.

Double-click to open (runs with pythonw, no console). Shows:
  - Garmin login health (and lets you re-login with MFA in a dialog)
  - Zwift mode (online/offline hosts file) and whether Zwift is running
  - The last unattended sync run and its result
  - Every Zwift ride from the last 30 days matched against Garmin
    Connect, so you can see at a glance what's in sync

Headless mode for Task Scheduler (no window, alerts only on failure):
    pythonw sync_gui.pyw --check-token

Requires: garminconnect, fitparse, keyring (same as the sync script).
"""

from __future__ import annotations

import datetime
import os
import queue
import shutil
import subprocess
import sys
import threading
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import sync_common as sc  # noqa: E402

# Bump on every release pushed to GitHub (shown in the title bar and the
# bottom-right corner; the update dialog shows the old -> new number).
APP_VERSION = "1.6.0"

SYNC_SCRIPT = os.path.join(HERE, "garmin_replace_sync.py")
ICON_FILE = os.path.join(HERE, "sync_icon.ico")
ICON_PNG = os.path.join(HERE, "sync_icon.png")
TASK_NAME = "GarminTokenCheck"
MATCH_TOLERANCE_SEC = sc.MATCH_TOLERANCE_SEC
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def console_python() -> str:
    """python.exe (not pythonw.exe), so child processes have a stdout."""
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "python.exe")
    return cand if os.path.basename(exe).lower() == "pythonw.exe" and os.path.exists(cand) else exe


def windowless_python() -> str:
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def fmt_ago(dt: datetime.datetime | None) -> str:
    if not dt:
        return "never"
    secs = (datetime.datetime.now() - dt).total_seconds()
    if secs < 0:
        return fmt_in(dt)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit} ago"
    return "just now"


def fmt_in(dt: datetime.datetime) -> str:
    secs = (dt - datetime.datetime.now()).total_seconds()
    if secs <= 0:
        return "expired " + fmt_ago(dt)
    h, m = int(secs // 3600), int(secs % 3600 // 60)
    return f"in {h}h {m}m" if h else f"in {m}m"


def parse_iso(s: str | None) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(s) if s else None
    except Exception:
        return None


def utc_to_local(dt: datetime.datetime) -> datetime.datetime:
    return dt.replace(tzinfo=datetime.timezone.utc).astimezone().replace(tzinfo=None)


# ======================================================================
# Headless token check (Task Scheduler)
# ======================================================================

def headless_check() -> int:
    ok, msg = sc.live_token_check()
    newly_failed = sc.record_token_check(ok, msg)
    st = sc.load_state()
    if not ok:
        last_alert = parse_iso(st.get("last_token_alert"))
        stale = not last_alert or (datetime.datetime.now() - last_alert).total_seconds() > 20 * 3600
        if newly_failed or stale:
            sc.notify(f"Garmin login has FAILED: {msg}\nOpen 'Zwift-Garmin Sync' and click Re-login before your next ride.",
                      title="Garmin token failed")
            sc.update_state(last_token_alert=sc.now_iso())
    print(("OK: " if ok else "FAILED: ") + msg)
    return 0 if ok else 1


# ======================================================================
# Auto-sync watcher (runs hidden at logon from the Startup folder)
# ======================================================================

WATCH_POLL_SEC = 15
SETTLE_SEC = 30  # give Zwift a moment to finish writing the .fit / start its own upload


def watch_log(msg: str) -> None:
    path = sc.watch_log_file()
    try:
        if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
            os.replace(path, path + ".old")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg.rstrip()}\n")
    except Exception:
        pass


def new_ride_since(started: datetime.datetime | None) -> bool:
    """Is there an original ride .fit written after Zwift started?"""
    folder = sc.CFG["zwift_activities_dir"]
    if not os.path.isdir(folder):
        return False
    # a ride's .fit is (re)written as the ride ends, so its mtime is after Zwift started
    cutoff = started.timestamp() if started else 0
    for name in os.listdir(folder):
        low = name.lower()
        if low.endswith(".fit") and not low.endswith("_modified.fit") and not low.startswith("inprogressactivity"):
            if os.path.getmtime(os.path.join(folder, name)) > cutoff:
                return True
    return False


def watch_loop(poll_sec: float = WATCH_POLL_SEC, settle_sec: float = SETTLE_SEC,
               stop_event: threading.Event | None = None, wait_for_lock: float = 0) -> int:
    """Waits for ZwiftApp.exe to start and stop. If the ride was in
    ONLINE mode, runs garmin_replace_sync.py once Zwift has closed.
    Offline rides are only recorded (they're not this Garmin account's).

    Runs inside the tray app as a thread (stop_event), or standalone
    with --watch (stopped via the stop file)."""
    import time

    stop_event = stop_event or threading.Event()
    lock = sc.FileLock(".watch.lock")
    deadline = time.time() + wait_for_lock
    while not lock.acquire():
        if time.time() >= deadline or stop_event.is_set():
            return 0  # someone else is already watching
        time.sleep(1)
    if os.path.exists(sc.watch_stop_file()):
        os.remove(sc.watch_stop_file())

    running = sc.zwift_running()
    ride_mode = sc.zwift_mode() if running else None
    since = sc.now_iso() if running else None
    watch_log(f"watcher started (pid {os.getpid()}); Zwift {'running' if running else 'not running'}")

    def beat(status: str, **extra) -> None:
        sc.write_watch_state(status=status, pid=os.getpid(), ride_mode=ride_mode, since=since, **extra)

    try:
        while True:
            if stop_event.is_set() or os.path.exists(sc.watch_stop_file()):
                if os.path.exists(sc.watch_stop_file()):
                    os.remove(sc.watch_stop_file())
                watch_log("stop requested -- exiting")
                sc.write_watch_state(status="stopped", pid=os.getpid())
                return 0
            now_running = sc.zwift_running()

            if now_running and not running:
                ride_mode = sc.zwift_mode()
                since = sc.now_iso()
                watch_log(f"Zwift started in {ride_mode.upper()} mode")
                if ride_mode == "online":
                    sc.touch_marker()  # same as the AHK hotkey: only rides from now on count

            elif running and not now_running:
                watch_log(f"Zwift closed (ride was {str(ride_mode).upper()} mode)")
                reopened = False
                if ride_mode != "online":
                    sc.record_ride_session(since, ride_mode)
                if ride_mode == "online":
                    beat("waiting")
                    time.sleep(settle_sec)
                    started = parse_iso(since)
                    if sc.zwift_running():  # restarted straight away -- treat as same session
                        watch_log("Zwift reopened, will sync when it closes again")
                        now_running = reopened = True
                    elif not new_ride_since(started):
                        sc.record_ride_session(since, ride_mode)
                        watch_log("no new ride file since Zwift started -- nothing to sync")
                    else:
                        sc.record_ride_session(since, ride_mode)
                        beat("syncing")
                        watch_log("running garmin_replace_sync.py")
                        p = subprocess.Popen([console_python(), "-u", SYNC_SCRIPT], cwd=HERE,
                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                             encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
                        # read output on a thread so we can keep heart-beating meanwhile
                        threading.Thread(target=lambda: [watch_log("  " + l) for l in p.stdout],
                                         daemon=True).start()
                        while p.poll() is None:
                            beat("syncing")
                            time.sleep(5)
                        watch_log(f"sync finished (exit code {p.returncode})")
                else:
                    watch_log("offline ride -- not synced to Garmin (offline rides aren't this account's)")
                if not reopened:
                    ride_mode, since = None, None

            running = now_running
            beat("riding" if running else "watching")
            stop_event.wait(poll_sec)
    except Exception as e:  # keep a record of why it died
        watch_log(f"watcher crashed: {e}\n{traceback.format_exc()}")
        sc.write_watch_state(status="stopped", pid=os.getpid(), error=str(e))
        raise
    finally:
        lock.release()


def autosync_enabled() -> bool:
    return os.path.exists(sc.startup_shortcut())


def start_in_tray_setting() -> bool:
    """What the 'Start hidden in the tray' checkbox shows. Until it's been
    chosen, auto-sync's Windows startup is what starts the app hidden."""
    chosen = sc.CFG.get("start_in_tray")
    return autosync_enabled() if chosen is None else bool(chosen)


def _make_shortcut(lnk: str, args: str, desc: str) -> None:
    ps = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut('" + lnk.replace("'", "''") + "'); "
        "$s.TargetPath = '" + windowless_python().replace("'", "''") + "'; "
        "$s.Arguments = '" + args.replace("'", "''") + "'; "
        "$s.WorkingDirectory = '" + HERE.replace("'", "''") + "'; "
        "$s.Description = '" + desc.replace("'", "''") + "'; "
        + ("$s.IconLocation = '" + ICON_FILE.replace("'", "''") + "'; " if os.path.exists(ICON_FILE) else "")
        + "$s.Save()"
    )
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    if r.returncode != 0 or not os.path.exists(lnk):
        raise RuntimeError((r.stderr or "could not create the Startup shortcut").strip().splitlines()[0])


def enable_autosync() -> tuple[bool, str]:
    """Startup-folder shortcut (no admin needed) that opens this app hidden
    in the tray at logon; the app runs the watcher itself."""
    try:
        _make_shortcut(sc.startup_shortcut(), f'"{os.path.abspath(__file__)}" --tray',
                       "Zwift -> Garmin Sync (tray + auto-sync)")
    except Exception as e:
        return False, str(e)
    return True, "Auto-sync on: the app now starts when you log in and syncs after online rides."


def disable_autosync() -> tuple[bool, str]:
    for lnk in (sc.startup_shortcut(), sc.legacy_startup_shortcut()):
        if os.path.exists(lnk):
            os.remove(lnk)
    return True, "Auto-sync off: the app no longer starts with Windows."


def migrate_legacy_setup() -> list[str]:
    """v1.0-1.2 ran a separate hidden watcher at logon plus a 4-hourly
    scheduled token check. The tray app now does both, so swap them over."""
    notes = []
    legacy = sc.legacy_startup_shortcut()
    if os.path.exists(legacy):
        ok, msg = enable_autosync()
        if ok:
            os.remove(legacy)
            notes.append("Moved auto-sync into the tray app (it now starts at login instead of the separate watcher).")
            if sc.watcher_alive():  # ask the old standalone watcher to exit; this app takes over
                try:
                    with open(sc.watch_stop_file(), "w"):
                        pass
                except OSError:
                    pass
        else:
            notes.append(f"Couldn't move auto-sync into the tray app: {msg}")
    q = subprocess.run(["schtasks", "/query", "/tn", TASK_NAME], capture_output=True, text=True,
                       creationflags=NO_WINDOW)
    if q.returncode == 0:
        r = subprocess.run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"], capture_output=True, text=True,
                           creationflags=NO_WINDOW)
        if r.returncode == 0:
            notes.append(f"Removed the old '{TASK_NAME}' scheduled task: the tray app checks your Garmin login hourly now.")
    return notes


# ======================================================================
# Self-update from GitHub (C:\scripts is a git checkout)
# ======================================================================

def find_git() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    for cand in (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe",
                 os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe")):
        if os.path.exists(cand):
            return cand
    return None


def git(*args: str, timeout: int = 90) -> subprocess.CompletedProcess:
    exe = find_git()
    if not exe:
        raise RuntimeError("Git isn't installed (or can't be found).")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")  # never hang waiting for a console prompt
    return subprocess.run([exe, "-C", HERE, *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env=env, creationflags=NO_WINDOW)


def git_ok(*args: str, timeout: int = 90) -> str:
    r = git(*args, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or f"git {args[0]} failed").strip())
    return r.stdout.strip()


def file_app_version() -> str:
    """APP_VERSION as written in this file on disk (differs from the
    running value right after an update has been pulled)."""
    import re
    try:
        with open(os.path.abspath(__file__), encoding="utf-8") as f:
            m = re.search(r'^APP_VERSION = "([^"]+)"', f.read(), re.M)
        return m.group(1) if m else APP_VERSION
    except Exception:
        return APP_VERSION


def git_commit() -> str | None:
    try:
        return git_ok("log", "-1", "--format=%h, %cd", "--date=format:%d %b %Y", timeout=10)
    except Exception:
        return None


def current_version() -> str:
    commit = git_commit()
    return f"v{file_app_version()}" + (f" ({commit})" if commit else "")


def check_for_update() -> list[str]:
    """Fetches from GitHub; returns the new commits' one-line summaries
    (empty list = up to date)."""
    if not os.path.isdir(os.path.join(HERE, ".git")):
        raise RuntimeError(f"{HERE} isn't a git checkout, so it can't update itself.")
    git_ok("fetch", "--quiet", "origin")
    out = git_ok("log", "--format=%s", "HEAD..@{u}")
    return [l for l in out.splitlines() if l.strip()]


def apply_update() -> str:
    """Fast-forward only: never merges or overwrites local edits."""
    dirty = git_ok("status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise RuntimeError("These files were edited on this PC, so the update was stopped to avoid "
                           "overwriting them:\n\n" + dirty + "\n\nTo throw those edits away and update, "
                           "run in PowerShell:\n  cd " + HERE + "; git checkout -- .; git pull")
    git_ok("pull", "--ff-only", "--quiet")
    return current_version()


# ======================================================================
# GUI
# ======================================================================

def run_gui() -> None:
    # Own taskbar identity, so Windows shows our icon instead of Python's
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ZwiftGarminSync.App")
    except Exception:
        pass
    import tkinter as tk
    from tkinter import messagebox, simpledialog, ttk

    GREEN, AMBER, RED, GREY = "#1f9d55", "#d68a00", "#d64545", "#8a8f98"

    class App(tk.Tk):
        def __init__(self) -> None:
            super().__init__()
            # Hide before anything is drawn, so a tray start never flashes the
            # window. After an update the user is at the window, so show it.
            chosen = sc.CFG.get("start_in_tray")
            self.start_hidden = "--after-update" not in sys.argv and (
                "--tray" in sys.argv if chosen is None else bool(chosen))
            if self.start_hidden:
                self.withdraw()
            self.title(f"Zwift → Garmin Sync  v{APP_VERSION}")
            self.tray = None
            self.watch_thread: threading.Thread | None = None
            self.watch_stop: threading.Event | None = None
            self._tray_failed: bool | None = None
            self._told_about_tray = False
            self.protocol("WM_DELETE_WINDOW", self.on_close)
            if os.path.exists(ICON_FILE):
                try:
                    self.iconbitmap(default=ICON_FILE)  # main window + every dialog
                except tk.TclError:
                    pass
            self.geometry("1040x720")
            self.minsize(860, 560)
            self.dark = bool(sc.CFG.get("dark_mode"))
            self.ui_q: queue.Queue = queue.Queue()
            self.busy: set[str] = set()
            self.last_token_ok: bool | None = None

            self._build()
            self.apply_theme(self.dark)
            self.after(100, self._pump)
            self.refresh_local()
            self.check_token()
            self.after(60 * 60 * 1000, self._hourly)
            self._last_watch_status = None
            self._tick_autosync()
            self.after(3000, lambda: self.check_updates(quiet=True))
            self.after(200, self._first_tray)
            self.after(1000, self._watch_show_requests)
            # auto-sync now lives in this app (v1.3); move older setups over
            for note in migrate_legacy_setup():
                self.log(note)
            if autosync_enabled():
                self.start_watch_thread()
            self.after(20000, self._daily)

        # ---------- tray ----------
        def _first_tray(self) -> None:
            ok = False
            try:
                ok = self.start_tray()
            finally:
                # no tray icon to click: leave a taskbar button instead
                if self.start_hidden and not ok and self.state() == "withdrawn":
                    self.iconify()

        def start_tray(self) -> bool:
            """Tray icon (needs pystray + Pillow). Returns False if they're missing."""
            if self.tray is not None:
                return True
            try:
                import pystray
            except ImportError:
                self.log("Tray icon off: run Settings… or close the window to install pystray + Pillow.")
                return False
            item = pystray.MenuItem
            menu = pystray.Menu(
                item("Open Zwift → Garmin Sync", lambda: self.ui(self.show_window), default=True),
                item(lambda _: self.tray_status_text(), None, enabled=False),
                pystray.Menu.SEPARATOR,
                item("Check Garmin login now", lambda: self.ui(self.check_token)),
                item("Fix rides not in sync…", lambda: self.ui(
                    lambda: (self.show_window(), self.compare(then=self.offer_fix_missed)))),
                item("Check for updates", lambda: self.ui(lambda: (self.show_window(), self.check_updates()))),
                pystray.Menu.SEPARATOR,
                item("Quit", lambda: self.ui(self.quit_app)),
            )
            self.tray = pystray.Icon("ZwiftGarminSync", self._tray_image(False), "Zwift → Garmin Sync", menu)
            threading.Thread(target=self.tray.run, daemon=True).start()
            self.render_token()  # sets the right icon + tooltip
            return True

        def _tray_image(self, failed: bool):
            from PIL import Image, ImageDraw
            try:
                img = Image.open(ICON_PNG).convert("RGBA").resize((64, 64), Image.LANCZOS)
            except Exception:
                img = Image.new("RGBA", (64, 64), (37, 99, 235, 255))
            if failed:  # red "!" badge over the corner = Garmin login needs attention
                d = ImageDraw.Draw(img)
                d.ellipse([30, 30, 63, 63], fill=(255, 255, 255, 255))
                d.ellipse([33, 33, 60, 60], fill=(220, 38, 38, 255))
                d.rectangle([45, 38, 48, 50], fill=(255, 255, 255, 255))
                d.rectangle([45, 53, 48, 56], fill=(255, 255, 255, 255))
            return img

        def tray_status_text(self) -> str:
            chk = sc.load_state().get("token_check") or {}
            garmin = "Garmin: FAILED, re-login needed" if chk and not chk.get("ok") else \
                     "Garmin: OK" if chk.get("ok") else "Garmin: not checked yet"
            auto = "auto-sync on" if sc.watcher_alive() else "auto-sync off"
            return f"{garmin} · {auto}"

        def update_tray(self, failed: bool) -> None:
            if self.tray is None:
                return
            try:
                if failed != self._tray_failed:
                    self.tray.icon = self._tray_image(failed)
                    self._tray_failed = failed
                self.tray.title = ("Zwift → Garmin Sync: Garmin login FAILED" if failed
                                   else f"Zwift → Garmin Sync v{APP_VERSION}")
                self.tray.update_menu()
            except Exception:
                pass

        def hide_to_tray(self) -> None:
            if not self.start_tray():
                return
            self.withdraw()
            if not self._told_about_tray and not self.start_hidden:
                self._told_about_tray = True
                threading.Thread(target=lambda: sc._toast(
                    "Still running in the tray",
                    "Zwift → Garmin Sync keeps checking your Garmin login. Right-click the bike icon to quit."),
                    daemon=True).start()

        def show_window(self) -> None:
            self.deiconify()
            self.state("normal")
            self.lift()
            self.attributes("-topmost", True)
            self.after(200, lambda: self.attributes("-topmost", False))
            self.focus_force()

        def on_close(self) -> None:
            if not sc.CFG.get("close_to_tray", True):
                self.quit_app()
                return
            if self.start_tray():
                self.hide_to_tray()
                return
            ans = messagebox.askyesnocancel(
                "Close to tray?",
                "To keep running in the system tray, the app needs two small Python packages "
                "(pystray and Pillow).\n\nYes = install them now and minimise to the tray\n"
                "No = just quit\nCancel = keep the window open", parent=self)
            if ans is None:
                return
            if not ans:
                self.quit_app()
                return
            self.install_tray_support(then_hide=True)

        def install_tray_support(self, then_hide: bool = False) -> None:
            self.log("Installing pystray + Pillow…")

            def work():
                r = subprocess.run([console_python(), "-m", "pip", "install", "--disable-pip-version-check",
                                    "pystray", "pillow"], capture_output=True, text=True, timeout=300,
                                   creationflags=NO_WINDOW)
                if r.returncode != 0:
                    raise RuntimeError((r.stderr or r.stdout).strip()[-800:])
                import importlib
                import site
                # pip may have created the per-user site folder just now
                try:
                    site.addsitedir(site.getusersitepackages())
                except Exception:
                    pass
                importlib.invalidate_caches()
                return True

            def done(_, err):
                if err:
                    messagebox.showerror("Couldn't install tray support", str(err), parent=self)
                    return
                self.log("Tray support installed.")
                if self.start_tray() and then_hide:
                    self.hide_to_tray()
            self.bg("tray-install", work, done)

        def _watch_show_requests(self) -> None:
            """Another launch of the app asks this one to come forward."""
            flag = os.path.join(sc.data_dir(), ".gui_show")
            if os.path.exists(flag):
                try:
                    os.remove(flag)
                except OSError:
                    pass
                self.show_window()
            if not getattr(self, "_closing", False):
                self.after(1000, self._watch_show_requests)

        def quit_app(self) -> None:
            if self.watch_thread is not None and self.watch_thread.is_alive():
                if not messagebox.askyesno(
                        "Quit?", "Auto-sync stops while the app is closed: rides won't be synced until you "
                        "open it again (it starts by itself next time you log in).\n\nQuit anyway?",
                        parent=self if self.state() != "withdrawn" else None):
                    return
            self.destroy()

        # ---------- once-a-day housekeeping ----------
        def _daily(self) -> None:
            last = parse_iso(sc.load_state().get("last_tidy"))
            if not last or (datetime.datetime.now() - last).total_seconds() > 20 * 3600:
                self.tidy(quiet=True)
            if not getattr(self, "_closing", False):
                self.after(60 * 60 * 1000, self._daily)

        def tidy(self, quiet: bool = False) -> None:
            try:
                days = int(sc.CFG.get("tidy_after_days") or 0)
            except ValueError:
                days = 30
            if days <= 0 and quiet:
                return

            def work():
                return sc.tidy_device_copies(max(days, 0))

            def done(files, err):
                sc.update_state(last_tidy=sc.now_iso())
                if err:
                    self.log(f"Tidy-up failed: {err}")
                    if not quiet:
                        messagebox.showerror("Tidy-up failed", str(err), parent=self)
                    return
                msg = (f"Tidy-up: moved {len(files)} old device cop{'y' if len(files) == 1 else 'ies'} "
                       f"(*_modified.fit) to the Recycle Bin." if files else "Tidy-up: nothing to clean.")
                self.log(msg)
                if not quiet:
                    messagebox.showinfo("Tidy-up", msg + "\n\nThe original ride files are never touched, so a "
                                        "device copy can always be made again.", parent=self)
            self.bg("tidy", work, done)

        # ---------- plumbing ----------
        def _pump(self) -> None:
            try:
                while not getattr(self, "_closing", False):
                    fn = self.ui_q.get_nowait()
                    fn()
            except queue.Empty:
                pass
            if not getattr(self, "_closing", False):
                self.after(100, self._pump)

        def destroy(self) -> None:
            self._closing = True  # stop handling queued UI updates for a closed window
            self.stop_watch_thread()
            if self.tray is not None:
                try:
                    self.tray.stop()  # otherwise a ghost icon lingers in the tray
                except Exception:
                    pass
                self.tray = None
            super().destroy()

        def ui(self, fn) -> None:
            """Schedule fn on the Tk thread (safe from worker threads)."""
            self.ui_q.put(fn)

        def bg(self, key: str, work, done=None) -> None:
            if key in self.busy:
                return
            self.busy.add(key)
            self._update_buttons()

            def runner():
                try:
                    res, err = work(), None
                except Exception as e:  # noqa: BLE001
                    res, err = None, e
                    self.log(f"[{key}] error: {e}")
                    self.log(traceback.format_exc(limit=3))

                def finish():
                    self.busy.discard(key)
                    self._update_buttons()
                    if done:
                        done(res, err)
                self.ui(finish)

            threading.Thread(target=runner, daemon=True).start()

        def log(self, line: str) -> None:
            stamp = datetime.datetime.now().strftime("%H:%M:%S")

            def add():
                self.logbox.configure(state="normal")
                self.logbox.insert("end", f"{stamp}  {line.rstrip()}\n")
                self.logbox.see("end")
                self.logbox.configure(state="disabled")
            self.ui(add)

        def ask_mfa_from_worker(self) -> str:
            """Called inside the login worker thread by garminconnect."""
            ev, box = threading.Event(), {}

            def ask():
                box["code"] = simpledialog.askstring(
                    "Garmin MFA", "Enter the code Garmin just sent you:", parent=self)
                ev.set()
            self.ui(ask)
            ev.wait()
            if not box.get("code"):
                raise RuntimeError("MFA cancelled")
            return box["code"].strip()

        # ---------- theme ----------
        def apply_theme(self, dark: bool) -> None:
            nonlocal GREEN, AMBER, RED, GREY
            self.dark = dark
            style = ttk.Style(self)
            self.option_clear()
            if dark:
                bg, fg, muted, field, border = "#1e1f22", "#e3e5e8", "#9aa0a8", "#26282c", "#3a3d43"
                btn, btn_hi, sel = "#34373c", "#41454b", "#2f5d8a"
                GREEN, AMBER, RED, GREY = "#3ecf8e", "#f0b429", "#ff6b6b", "#8a9099"
                style.theme_use("clam")
                style.configure(".", background=bg, foreground=fg, fieldbackground=field, bordercolor=border,
                                lightcolor=border, darkcolor=border, troughcolor=bg, insertcolor=fg,
                                selectbackground=sel, selectforeground="#ffffff")
                style.configure("TButton", background=btn, foreground=fg, padding=(10, 4))
                style.map("TButton", background=[("disabled", bg), ("pressed", sel), ("active", btn_hi)],
                          foreground=[("disabled", "#5c6068")])
                style.configure("Treeview", background=field, fieldbackground=field, foreground=fg)
                style.map("Treeview", background=[("selected", sel)], foreground=[("selected", "#ffffff")])
                style.configure("Treeview.Heading", background=btn, foreground=fg, relief="flat")
                style.map("Treeview.Heading", background=[("active", btn_hi)])
                style.configure("TEntry", fieldbackground=field, foreground=fg)
                style.configure("TCheckbutton", background=bg, foreground=fg, indicatorbackground=field)
                style.map("TCheckbutton", indicatorbackground=[("selected", sel)])
                style.configure("Vertical.TScrollbar", background=btn, arrowcolor=fg, troughcolor=bg,
                                bordercolor=bg, lightcolor=btn, darkcolor=btn, gripcount=0)
                style.map("Vertical.TScrollbar", background=[("active", btn_hi)])
                for k, v in (("*Background", bg), ("*Foreground", fg), ("*Entry.Background", field),
                             ("*selectBackground", sel), ("*insertBackground", fg)):
                    self.option_add(k, v)
                log_bg = field
            else:
                muted, fg, log_bg, bg = "#555555", "#000000", "#fafafa", None
                GREEN, AMBER, RED, GREY = "#1f9d55", "#d68a00", "#d64545", "#8a8f98"
                try:
                    style.theme_use("vista")
                except tk.TclError:
                    style.theme_use("clam")
                border = "#c8c8c8"
            style.configure("Card.TFrame", relief="solid", borderwidth=1, bordercolor=border)
            style.configure("Head.TLabel", font=("Segoe UI", 10, "bold"))
            style.configure("Big.TLabel", font=("Segoe UI", 13, "bold"))
            style.configure("Small.TLabel", foreground=muted, font=("Segoe UI", 9))
            style.configure("Treeview", rowheight=24)
            self.configure(bg=bg or "SystemButtonFace")
            self.logbox.configure(bg=log_bg, fg=fg, insertbackground=fg)
            for tag, col in (("ok", GREEN), ("warn", AMBER), ("bad", RED), ("muted", GREY)):
                self.tree.tag_configure(tag, foreground=col)
            self.btn_theme.configure(text="☀ Light mode" if dark else "☾ Dark mode")
            self.dark_titlebar(self, dark)
            # re-render coloured headlines with the new palette
            self.render_token()
            self.render_last_run()
            if hasattr(self, "_zwift_card"):
                self._set_card(self.z_bar, self.z_big, self.z_detail, *self._zwift_card)
            if hasattr(self, "_last_watch_status"):
                self.render_autosync()

        def dark_titlebar(self, win, dark: bool) -> None:
            """Windows 10/11 dark title bar (no-op elsewhere)."""
            try:
                import ctypes
                win.update_idletasks()
                hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
                val = ctypes.c_int(1 if dark else 0)
                for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new, old builds)
                    if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), 4) == 0:
                        break
            except Exception:
                pass

        def toggle_theme(self) -> None:
            self.apply_theme(not self.dark)
            sc.CFG["dark_mode"] = self.dark
            sc.save_config(sc.CFG)

        def toplevel(self, title: str):
            d = tk.Toplevel(self)
            d.title(title)
            d.transient(self)
            if self.dark:
                d.configure(bg="#1e1f22")
                self.after(10, lambda: self.dark_titlebar(d, True))
            return d

        def toggle_start_in_tray(self) -> None:
            on = self.tray_var.get()
            sc.CFG["start_in_tray"] = on
            sc.save_config(sc.CFG)
            self.log("Next start: hidden in the tray." if on else "Next start: the window opens.")

        # ---------- layout ----------
        def _card(self, parent, title: str):
            outer = ttk.Frame(parent, style="Card.TFrame", padding=(0, 0))
            bar = tk.Frame(outer, width=6, bg=GREY)
            bar.pack(side="left", fill="y")
            body = ttk.Frame(outer, padding=(12, 10))
            body.pack(side="left", fill="both", expand=True)
            ttk.Label(body, text=title, style="Head.TLabel").pack(anchor="w")
            big = ttk.Label(body, text="…", style="Big.TLabel")
            big.pack(anchor="w", pady=(4, 2))
            detail = ttk.Label(body, text="", style="Small.TLabel", wraplength=290, justify="left")
            detail.pack(anchor="w", fill="x")
            btns = ttk.Frame(body)
            btns.pack(anchor="w", pady=(8, 0))
            return outer, bar, big, detail, btns

        def _build(self) -> None:
            top = ttk.Frame(self, padding=10)
            top.pack(fill="x")
            for i in range(3):
                top.columnconfigure(i, weight=1, uniform="cards")

            c, self.g_bar, self.g_big, self.g_detail, b = self._card(top, "Garmin login")
            c.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
            self.btn_check = ttk.Button(b, text="Check now", command=self.check_token)
            self.btn_check.pack(side="left")
            self.btn_login = ttk.Button(b, text="Re-login to Garmin…", command=self.relogin_dialog)
            self.btn_login.pack(side="left", padx=6)

            c, self.z_bar, self.z_big, self.z_detail, b = self._card(top, "Zwift")
            c.grid(row=0, column=1, sticky="nsew", padx=4)
            self.btn_mode = ttk.Button(b, text="Switch mode", command=self.toggle_mode)
            self.btn_mode.pack(side="left")
            self.btn_auto = ttk.Button(b, text="Auto-sync…", command=self.toggle_autosync)
            self.btn_auto.pack(side="left", padx=6)
            self.z_auto = ttk.Label(b.master, text="", font=("Segoe UI", 9, "bold"))
            self.z_auto.pack(anchor="w", before=b, pady=(4, 0))
            self.mode = "unknown"
            self.zwift_is_running = False

            c, self.s_bar, self.s_big, self.s_detail, b = self._card(top, "Last sync run")
            c.grid(row=0, column=2, sticky="nsew", padx=(8, 0))
            self.btn_sync = ttk.Button(b, text="Run sync now…", command=self.run_sync)
            self.btn_sync.pack(side="left")
            ttk.Button(b, text="History", command=self.show_history).pack(side="left", padx=6)

            # footer
            foot = ttk.Frame(self, padding=(10, 0, 10, 8))
            foot.pack(side="bottom", fill="x")
            self.tray_var = tk.BooleanVar(value=start_in_tray_setting())
            ttk.Checkbutton(foot, text="Start hidden in the tray", variable=self.tray_var,
                            command=self.toggle_start_in_tray).pack(side="left")
            self.version_label = ttk.Label(foot, text=f"v{APP_VERSION}", style="Small.TLabel")
            self.version_label.pack(side="right")

            # rides
            mid = ttk.Frame(self, padding=(10, 0, 10, 0))
            hdr = ttk.Frame(mid)
            hdr.pack(fill="x", pady=(4, 4))
            ttk.Label(hdr, text="Rides — last 30 days", style="Head.TLabel").pack(side="left")
            self.summary = ttk.Label(hdr, text="", style="Small.TLabel")
            self.btn_upload = ttk.Button(hdr, text="Fix selected…", width=30, command=self.fix_selected)
            self.btn_upload.pack(side="right")
            self.btn_compare = ttk.Button(hdr, text="Compare with Garmin", command=self.compare)
            self.btn_compare.pack(side="right", padx=6)
            self.btn_delete = ttk.Button(hdr, text="Delete…", command=self.delete_selected)
            self.btn_delete.pack(side="right")
            self.summary.pack(side="left", padx=12)  # last, so it's what gets cut when space is short

            cols = ("when", "source", "garmin", "status")
            tv = ttk.Treeview(mid, columns=cols, show="headings", selectmode="extended", height=10)
            for col, text, w in (("when", "Ride start", 150), ("source", "Local file", 300),
                                 ("garmin", "Garmin activity", 260), ("status", "Status", 260)):
                tv.heading(col, text=text)
                tv.column(col, width=w, anchor="w")
            tv.tag_configure("ok", foreground=GREEN)
            tv.tag_configure("warn", foreground=AMBER)
            tv.tag_configure("bad", foreground=RED)
            tv.tag_configure("muted", foreground=GREY)
            sb = ttk.Scrollbar(mid, orient="vertical", command=tv.yview)
            tv.configure(yscrollcommand=sb.set)
            tv.pack(side="left", fill="both", expand=True)
            sb.pack(side="left", fill="y")
            tv.bind("<<TreeviewSelect>>", lambda e: self._update_buttons())
            tv.bind("<Delete>", lambda e: self.delete_selected())
            self.tree = tv
            self.rows: dict[str, dict] = {}

            # log
            bot = ttk.Frame(self, padding=10)
            bot.pack(side="bottom", fill="both")
            mid.pack(fill="both", expand=True)  # last: the ride list gives way first in a small window
            lh = ttk.Frame(bot)
            lh.pack(fill="x", pady=(0, 4))
            ttk.Label(lh, text="Log", style="Head.TLabel").pack(side="left")
            self.btn_settings = ttk.Button(lh, text="Settings…", command=self.settings_dialog)
            self.btn_settings.pack(side="right")
            self.btn_theme = ttk.Button(lh, text="☾ Dark mode", command=self.toggle_theme)
            self.btn_theme.pack(side="right", padx=6)
            ttk.Button(lh, text="Activities folder", command=self.open_activities).pack(side="right", padx=6)
            ttk.Button(lh, text="Auto-sync log", command=self.open_autosync_log).pack(side="right")
            self.btn_update = ttk.Button(lh, text="Check for updates", command=self.check_updates)
            self.btn_update.pack(side="left", padx=(12, 0))
            self.logbox = tk.Text(bot, height=9, wrap="word", state="disabled",
                                  font=("Consolas", 9), relief="flat", borderwidth=0,
                                  highlightthickness=1, highlightcolor="#3a3d43", highlightbackground="#888")
            self.logbox.pack(fill="both", expand=True)

            def fill_version():
                commit = git_commit()
                if commit:
                    self.ui(lambda: self.version_label.configure(text=f"v{APP_VERSION}  ·  {commit}"))
            threading.Thread(target=fill_version, daemon=True).start()

        def _set_card(self, bar, big, detail, color, headline, text) -> None:
            bar.configure(bg=color)
            big.configure(text=headline, foreground=color)
            detail.configure(text=text)

        def _update_buttons(self) -> None:
            def st(btn, key):
                btn.configure(state="disabled" if key in self.busy else "normal")
            st(self.btn_check, "token")
            st(self.btn_login, "login")
            st(self.btn_sync, "sync")
            st(self.btn_compare, "compare")
            st(self.btn_mode, "mode")
            st(self.btn_update, "update")
            kinds = [self.rows[i].get("fix") for i in self.tree.selection() if i in self.rows]
            kinds = [k for k in kinds if k]
            if not kinds:
                label = "Fix selected…"
            elif all(k == "replace" for k in kinds):
                label = f"Replace with device copy ({len(kinds)})…" if len(kinds) > 1 else "Replace with device copy…"
            elif all(k in ("upload", "upload_unsure") for k in kinds):
                label = f"Upload to Garmin ({len(kinds)})…" if len(kinds) > 1 else "Upload to Garmin…"
            elif all(k == "dedupe" for k in kinds):
                label = f"Remove duplicates ({len(kinds)})…" if len(kinds) > 1 else "Remove duplicate…"
            else:
                label = f"Fix {len(kinds)} rides…"
            self.btn_upload.configure(text=label,
                                      state="normal" if kinds and "fix" not in self.busy else "disabled")
            n = len(self.selected_rides())
            self.btn_delete.configure(text=f"Delete ({n})…" if n > 1 else "Delete…",
                                      state="normal" if n and not self.busy & {"fix", "sync", "delete"}
                                      else "disabled")

        # ---------- Garmin token ----------
        def render_token(self) -> None:
            info = sc.local_token_info()
            chk = sc.load_state().get("token_check") or {}
            checked = parse_iso(chk.get("time"))
            lines = []
            if not info.get("exists"):
                color, head = RED, "Not logged in"
                lines.append("No saved tokens. Click Re-login to Garmin.")
            elif chk and not chk.get("ok"):
                color, head = RED, "FAILED — re-login needed"
                lines.append(chk.get("message", ""))
                since = parse_iso(chk.get("failed_since"))
                if since:
                    lines.append(f"Failing since {since:%a %d %b %H:%M}.")
            elif chk.get("ok"):
                color, head = GREEN, "OK"
                lines.append(chk.get("message", ""))
            else:
                color, head = AMBER, "Not checked yet"
            if info.get("access_expires") and color != RED:
                lines.append(f"Access token {fmt_in(info['access_expires'])} (auto-refreshes).")
            if info.get("saved"):
                lines.append(f"Tokens saved {fmt_ago(info['saved'])}.")
            lines.append(f"Last checked {fmt_ago(checked)}.")
            self._set_card(self.g_bar, self.g_big, self.g_detail, color, head, "\n".join(l for l in lines if l))
            self.update_tray(failed=(color == RED))

        def check_token(self) -> None:
            self.g_big.configure(text="Checking…", foreground=GREY)
            self.log("Checking Garmin tokens (no password used)…")

            def work():
                ok, msg = sc.live_token_check()
                newly_failed = sc.record_token_check(ok, msg)
                return ok, msg, newly_failed

            def done(res, err):
                if res:
                    ok, msg, newly_failed = res
                    self.log(("Token OK: " if ok else "Token FAILED: ") + msg)
                    if newly_failed:
                        sc.notify(f"Garmin login has FAILED: {msg}", title="Garmin token failed")
                        sc.update_state(last_token_alert=sc.now_iso())
                    first = self.last_token_ok is None
                    self.last_token_ok = ok
                    if ok and first:  # fill the ride table at startup without a click
                        self.compare(quiet=True, then=self.nudge_fixable)
                self.render_token()
            self.bg("token", work, done)

        def _hourly(self) -> None:
            self.check_token()
            self.refresh_local(rides=False)
            self.compare(quiet=True, then=self.nudge_fixable)
            self.after(60 * 60 * 1000, self._hourly)

        def nudge_fixable(self) -> None:
            """While hidden in the tray: one toast a day if rides need a fix."""
            n = len(self.fixable_rows())
            last = parse_iso(sc.load_state().get("last_fix_nudge"))
            if (n and self.state() == "withdrawn"
                    and (not last or (datetime.datetime.now() - last).total_seconds() > 20 * 3600)):
                sc.update_state(last_fix_nudge=sc.now_iso())
                threading.Thread(target=lambda: sc._toast(
                    f"{n} ride(s) not in sync with Garmin",
                    "Right-click the bike icon in the tray → Fix rides not in sync."), daemon=True).start()

        def relogin_dialog(self) -> None:
            saved = None
            try:
                saved = sc.get_saved_password()
            except Exception as e:  # noqa: BLE001
                self.log(f"keyring unavailable: {e}")

            saved_for = sc.garmin_email()
            d = self.toplevel("Re-login to Garmin")
            d.resizable(False, False)
            f = ttk.Frame(d, padding=16)
            f.pack()
            ttk.Label(f, text="Garmin account", style="Head.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
            ttk.Label(f, text="Email").grid(row=1, column=0, sticky="w", pady=(4, 6))
            em = ttk.Entry(f, width=32)
            em.insert(0, sc.garmin_email())
            em.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(4, 6))
            ttk.Label(f, text="Password").grid(row=2, column=0, sticky="w")
            pw = ttk.Entry(f, show="•", width=32)
            pw.grid(row=2, column=1, sticky="w", padx=(8, 0))
            hint = ("Leave blank to use the password saved in Windows Credential Manager."
                    if saved else "No saved password found — enter it here.")
            ttk.Label(f, text=hint, style="Small.TLabel", wraplength=330).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 6))
            save_var = tk.BooleanVar(value=not saved)
            ttk.Checkbutton(f, text="Save this password to Windows Credential Manager",
                            variable=save_var).grid(row=4, column=0, columnspan=2, sticky="w")
            ttk.Label(f, text="If Garmin asks for an MFA code, a box will pop up for it.",
                      style="Small.TLabel").grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 0))
            bf = ttk.Frame(f)
            bf.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))

            def go():
                email = em.get().strip()
                if "@" not in email:
                    messagebox.showerror("Email needed", "Enter your Garmin account email.", parent=d)
                    return
                if email != sc.CFG.get("garmin_email"):
                    sc.CFG["garmin_email"] = email  # stored only in local sync_config.json
                    sc.save_config(sc.CFG)
                password = pw.get() or (saved if email == saved_for else None)
                if not password:
                    messagebox.showerror("Password needed", "Enter your Garmin password.", parent=d)
                    return
                if pw.get() and save_var.get():
                    try:
                        sc.save_password(pw.get(), email)
                        self.log("Saved password to Windows Credential Manager.")
                    except Exception as e:
                        self.log(f"Could not save password: {e}")
                d.destroy()
                self.do_relogin(password)

            ttk.Button(bf, text="Cancel", command=d.destroy).pack(side="right")
            ttk.Button(bf, text="Log in", command=go).pack(side="right", padx=6)
            (pw if em.get() else em).focus_set()
            d.bind("<Return>", lambda e: go())
            d.grab_set()

        def do_relogin(self, password: str) -> None:
            self.g_big.configure(text="Logging in…", foreground=GREY)
            self.log("Starting fresh Garmin login…")

            def work():
                from garminconnect import Garmin
                store = sc.CFG["garmin_tokenstore"]
                os.makedirs(store, exist_ok=True)
                tok = sc.token_file()
                backup = tok + ".bak"
                # move old tokens aside so login() does a real SSO login
                if os.path.exists(tok):
                    shutil.move(tok, backup)
                try:
                    g = Garmin(sc.garmin_email(), password, prompt_mfa=self.ask_mfa_from_worker)
                    g.login(tokenstore=store)
                    g.client.dump(store)
                    if not os.path.exists(tok):
                        raise RuntimeError("login succeeded but no token file was written")
                except Exception:
                    if os.path.exists(backup) and not os.path.exists(tok):
                        shutil.move(backup, tok)  # put the old ones back
                    raise
                if os.path.exists(backup):
                    os.remove(backup)
                name = None
                try:
                    name = g.get_full_name()
                except Exception:
                    pass
                return name

            def done(name, err):
                if err:
                    msg = str(err).splitlines()[0] if str(err) else type(err).__name__
                    sc.record_token_check(False, f"Re-login failed: {msg}")
                    messagebox.showerror("Garmin login failed", str(err), parent=self)
                else:
                    sc.record_token_check(True, f"Logged in{f' as {name}' if name else ''}. Tokens saved.")
                    self.last_token_ok = True
                    self.log("Garmin login OK — new tokens saved.")
                    sc.update_state(last_token_alert=None)
                    # rides may have been left as Zwift's copy while the login was down
                    self.compare(quiet=True, then=self.offer_fix_missed)
                self.render_token()
            self.bg("login", work, done)

        def offer_fix_missed(self) -> None:
            rows = self.fixable_rows()
            if not rows:
                self.log("No rides were left behind while the login was down.")
                return
            self.show_window()
            self.tree.selection_set(rows)
            self.tree.see(rows[0])
            if messagebox.askyesno(
                    "Fix missed rides?",
                    f"{len(rows)} ride(s) aren't fully in sync, probably from while the Garmin login was down "
                    "(they're selected in the list).\n\nFix them now? Offline rides are never included.",
                    parent=self):
                self.fix_selected(confirm=False)

        # ---------- Zwift + last run ----------
        def refresh_local(self, rides: bool = True) -> None:
            self.render_token()
            self.render_last_run()
            populate_rides = rides

            def work():
                return sc.zwift_mode(), sc.zwift_running(), sc.local_rides(30)

            def done(res, err):
                if not res:
                    return
                mode, running, rides = res
                self.mode, self.zwift_is_running = mode, running
                self.btn_mode.configure(text={"online": "Switch to OFFLINE", "offline": "Switch to ONLINE"}
                                        .get(mode, "Set mode…"))
                folder = sc.CFG["zwift_activities_dir"]
                lines = [f"{len(rides)} ride(s) in the last 30 days." if os.path.isdir(folder)
                         else f"Activities folder not found:\n{folder}"]
                lines.append("ZwiftApp is running." if running else "Zwift is not running.")
                if mode == "online":
                    color, head = GREEN, "Online mode"
                elif mode == "offline":
                    color, head = AMBER, "Offline mode (zoffline)"
                    lines.append("Offline rides aren't auto-synced to Garmin by Zwift.")
                else:
                    color, head = GREY, "Mode unknown"
                    lines.append("hosts file matches neither hosts.online nor hosts.offline.")
                self._zwift_card = (color, head, "\n".join(lines))
                self._set_card(self.z_bar, self.z_big, self.z_detail, *self._zwift_card)
                if populate_rides:
                    self.populate(rides, None)
            self.bg("local", work, done)

        def toggle_mode(self) -> None:
            if self.mode == "online":
                target = "offline"
            elif self.mode == "offline":
                target = "online"
            else:
                ans = messagebox.askyesnocancel(
                    "Set Zwift mode", "Current mode is unknown.\n\nYes = ONLINE (real Zwift)\nNo = OFFLINE (zoffline)",
                    parent=self)
                if ans is None:
                    return
                target = "online" if ans else "offline"
            msg = f"Switch Zwift to {target.upper()} mode?\n\nWindows will ask for admin permission (it edits the hosts file)."
            if self.zwift_is_running:
                msg += "\n\n⚠ Zwift is running and will be closed."
            if target == "offline":
                msg += "\n\nOffline rides aren't synced to Garmin automatically."
            if not messagebox.askyesno("Switch Zwift mode", msg, parent=self):
                return
            self.z_big.configure(text=f"Switching to {target}…", foreground=GREY)
            self.log(f"Switching Zwift to {target} (approve the Windows admin prompt)…")

            def done(res, err):
                ok, text = res if res else (False, str(err))
                self.log(text)
                if not ok:
                    messagebox.showerror("Switch failed", text, parent=self)
                self.refresh_local(rides=False)
            self.bg("mode", lambda: sc.switch_zwift_mode(target), done)

        # ---------- auto-sync ----------
        def render_autosync(self) -> None:
            st = sc.read_watch_state()
            alive = sc.watcher_alive(st)
            enabled = autosync_enabled()
            status = st.get("status") if alive else None
            if alive:
                text, color = {
                    "riding": (f"● Auto-sync ON — ride in progress ({str(st.get('ride_mode') or '?').upper()}), "
                               "will sync when Zwift closes", GREEN),
                    "waiting": ("● Auto-sync ON — Zwift closed, syncing in a moment…", AMBER),
                    "syncing": ("● Auto-sync ON — syncing your ride now…", AMBER),
                }.get(status, ("● Auto-sync ON — will sync when Zwift closes", GREEN))
            elif enabled:
                text, color = "● Auto-sync is on but not watching yet (click Auto-sync if this doesn't clear)", AMBER
            else:
                text, color = "○ Auto-sync OFF — only the AHK hotkey syncs", GREY
            self.z_auto.configure(text=text, foreground=color, wraplength=300)
            self.btn_auto.configure(text="Auto-sync: ON" if alive else "Auto-sync: OFF")
            self.tray_var.set(start_in_tray_setting())  # follows auto-sync until it's been chosen
            # a sync the watcher ran just finished -> refresh the panels
            if self._last_watch_status == "syncing" and status != "syncing":
                self.render_last_run()
                self.render_token()
                self.compare(quiet=True)
            self._last_watch_status = status

        def open_autosync_log(self) -> None:
            path = sc.watch_log_file()
            if os.path.exists(path):
                os.startfile(path)
            else:
                messagebox.showinfo("Auto-sync log", "Nothing logged yet — turn on auto-sync first.", parent=self)

        def _tick_autosync(self) -> None:
            try:
                self.render_autosync()
            finally:
                self.after(5000, self._tick_autosync)

        # ---------- self-update ----------
        def check_updates(self, quiet: bool = False) -> None:
            if not quiet:
                self.log("Checking GitHub for updates…")

            def work():
                return current_version(), check_for_update()

            def done(res, err):
                if err:
                    if quiet:
                        self.log(f"Update check skipped: {str(err).splitlines()[0]}")
                    else:
                        messagebox.showerror("Couldn't check for updates", str(err), parent=self)
                    return
                version, new = res
                if not new:
                    self.btn_update.configure(text="Check for updates")
                    self.log(f"Up to date — version {version}.")
                    if not quiet:
                        messagebox.showinfo("Up to date", f"You have the latest version.\n\n{version}", parent=self)
                    return
                self.btn_update.configure(text=f"⬆ Update available ({len(new)})")
                self.log(f"Update available: {len(new)} new change(s).")
                if not quiet:
                    self.offer_update(new)
            self.bg("update", work, done)

        def offer_update(self, new: list[str]) -> None:
            shown = "\n".join(f"• {s}" for s in new[:10]) + ("\n• …" if len(new) > 10 else "")
            if not messagebox.askyesno("Update available",
                                       f"What's new:\n\n{shown}\n\nUpdate now? The app restarts afterwards.",
                                       parent=self):
                return
            st = sc.read_watch_state()
            if sc.watcher_alive(st) and st.get("status") in ("syncing", "waiting"):
                messagebox.showwarning("Sync in progress", "Auto-sync is syncing a ride right now. "
                                       "Try again once it's finished.", parent=self)
                return
            self.log("Updating from GitHub…")

            def work():
                return apply_update()

            def done(version, err):
                if err:
                    messagebox.showerror("Update failed", str(err), parent=self)
                    return
                # the restarted app starts its own auto-sync watcher on the new code
                self.log(f"Updated to {version}. Restarting…")
                messagebox.showinfo("Updated", f"Updated to {version}.\n\nThe app will now restart.", parent=self)
                subprocess.Popen([windowless_python(), os.path.abspath(__file__), "--after-update"], cwd=HERE,
                                 creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0),
                                 close_fds=True)
                self.destroy()
            self.bg("update", work, done)

        def start_watch_thread(self) -> None:
            if self.watch_thread is not None and self.watch_thread.is_alive():
                return
            self.watch_stop = threading.Event()
            stop = self.watch_stop

            def run():
                try:
                    # wait for the lock: an old standalone watcher, or the app we're
                    # replacing after an update, may still be shutting down
                    watch_loop(stop_event=stop, wait_for_lock=90)
                except Exception as e:  # details are in auto_sync.log
                    self.log(f"Auto-sync watcher stopped with an error: {e}")
            self.watch_thread = threading.Thread(target=run, daemon=True, name="auto-sync")
            self.watch_thread.start()

        def stop_watch_thread(self) -> None:
            if self.watch_stop is not None:
                self.watch_stop.set()

        def toggle_autosync(self) -> None:
            alive, enabled = sc.watcher_alive(), autosync_enabled()
            if enabled and not alive:
                if messagebox.askyesno("Auto-sync", "Auto-sync is on but isn't watching right now.\n\n"
                                       "Yes = start watching again\nNo = turn auto-sync off", parent=self):
                    self.start_watch_thread()
                    self.log("Auto-sync watching again.")
                    self.after(1500, self.render_autosync)
                    return
                ok, msg = disable_autosync()
                self.stop_watch_thread()
            elif enabled:
                if not messagebox.askyesno("Turn off auto-sync?",
                                           "Stop watching for rides and stop starting with Windows?\n\n"
                                           "Your AHK hotkey will still sync as before.", parent=self):
                    return
                ok, msg = disable_autosync()
                self.stop_watch_thread()
            else:
                if not messagebox.askyesno(
                        "Turn on auto-sync?",
                        "This app will start when you log in to Windows (hidden in the tray, unless you've "
                        "unticked 'Start hidden in the tray'), and whenever Zwift "
                        "closes after an ONLINE ride it runs the sync for you (same as the hotkey).\n\n"
                        "OFFLINE rides are never sent to Garmin.\n\nYou can keep using the AHK hotkey: if both "
                        "fire, only one sync runs, and a second one sees the ride is already done.", parent=self):
                    return
                ok, msg = enable_autosync()
                if ok:
                    self.start_watch_thread()
            self.log(msg)
            if not ok:
                messagebox.showerror("Auto-sync", msg, parent=self)
            self.after(1500, self.render_autosync)

        def render_last_run(self) -> None:
            run = sc.load_state().get("last_run")
            if not run:
                self._set_card(self.s_bar, self.s_big, self.s_detail, GREY, "No runs recorded",
                               "The sync script records each run here (from this version on).")
                return
            t = parse_iso(run.get("time"))
            color = {"ok": GREEN, "warn": AMBER, "unconfirmed": AMBER}.get(run.get("result"), RED)
            head = {"ok": "Success", "warn": "Nothing done", "unconfirmed": "Not confirmed"}.get(run.get("result"), "Failed")
            text = f"{t:%a %d %b %H:%M} ({fmt_ago(t)})\n{run.get('message', '')}" if t else run.get("message", "")
            self._set_card(self.s_bar, self.s_big, self.s_detail, color, head, text)

        def show_history(self) -> None:
            hist = sc.load_state().get("run_history", [])
            d = self.toplevel("Sync run history")
            d.geometry("760x360")
            tv = ttk.Treeview(d, columns=("t", "r", "m"), show="headings")
            for c, t, w in (("t", "Time", 150), ("r", "Result", 70), ("m", "Message", 520)):
                tv.heading(c, text=t)
                tv.column(c, width=w, anchor="w")
            for h in hist:
                tv.insert("", "end", values=(h.get("time", "").replace("T", " "), h.get("result"), h.get("message")))
            tv.pack(fill="both", expand=True, padx=8, pady=8)
            if not hist:
                ttk.Label(d, text="No runs recorded yet.").pack()

        def open_activities(self) -> None:
            folder = sc.CFG["zwift_activities_dir"]
            if os.path.isdir(folder):
                os.startfile(folder)
            else:
                messagebox.showwarning("Not found", f"Folder not found:\n{folder}\n\nFix it in Settings.", parent=self)

        def run_sync(self) -> None:
            if not messagebox.askyesno(
                    "Run sync now?",
                    "This runs garmin_replace_sync.py now: it takes the newest Zwift ride since the "
                    "'online' marker (or the last hour), deletes Zwift's copy on Garmin and uploads the "
                    "device copy in its place.\n\nRun it?", parent=self):
                return
            self.log("Running garmin_replace_sync.py …")

            def work():
                p = subprocess.Popen([console_python(), "-u", SYNC_SCRIPT, "--quiet"], cwd=HERE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding="utf-8", errors="replace",
                                     creationflags=NO_WINDOW)
                for line in p.stdout:
                    self.log("  " + line)
                return p.wait()

            def done(code, err):
                self.log(f"Sync script finished (exit code {code}).")
                self.render_last_run()
                self.render_token()
                self.compare()
            self.bg("sync", work, done)

        # ---------- ride table ----------
        def populate(self, rides, garmin_acts) -> None:
            self.tree.delete(*self.tree.get_children())
            self.rows.clear()
            used = set()
            counts = {"sync": 0, "replace": 0, "dup": 0, "missing": 0, "offline": 0}
            for r in rides:
                start = r["start_utc"]
                when = utc_to_local(start) if start else datetime.datetime.fromtimestamp(r["mtime"])
                src = r["name"] + ("  (+ device copy)" if r["faked"] else "")
                mode = r.get("mode")
                garmin_txt, tag, status, fix, dup_ids = "—", "muted", "Not compared yet", None, []
                if mode == "offline":
                    src += "  · offline"
                if garmin_acts is not None:
                    matches = []
                    if start:
                        matches = [a for a in garmin_acts if a["_id"] not in used and a["_start"]
                                   and abs((a["_start"] - start).total_seconds()) <= MATCH_TOLERANCE_SEC]
                    used.update(a["_id"] for a in matches)
                    zwift = [a for a in matches if a["_maker"] == "ZWIFT"]
                    device = [a for a in matches if a["_maker"] != "ZWIFT"]
                    if matches:
                        garmin_txt = "  +  ".join(f"{a['_name']}  [{a['_id']}]" for a in matches)
                    if zwift and device:
                        # the sync left both in place (it never deletes when a device copy exists)
                        tag, fix, dup_ids = "warn", "dedupe", [a["_id"] for a in zwift]
                        status = "⚠ Duplicate — Zwift's copy + device copy"
                        counts["dup"] += 1
                    elif len(device) > 1:
                        tag, status = "warn", f"⚠ {len(device)} device copies on Garmin — delete one in Garmin Connect"
                        counts["dup"] += 1
                    elif zwift:
                        tag, status, fix = "warn", "⚠ Zwift's copy — not replaced yet", "replace"
                        counts["replace"] += 1
                    elif device:
                        maker = device[0]["_maker"]
                        status = f"✔ In sync (device copy, {maker.title()})" if maker else "✔ On Garmin"
                        tag = "ok"
                        counts["sync"] += 1
                    elif mode == "offline":
                        # someone else's ride on this PC: never goes to this Garmin account
                        tag, status = "muted", "Offline ride — not synced (by design)"
                        counts["offline"] += 1
                    elif r["faked"]:
                        tag, status, fix = "bad", "✖ MISSING — device copy made but not on Garmin", "upload"
                        counts["missing"] += 1
                    elif mode == "online":
                        tag, status, fix = "bad", "✖ Online ride, not on Garmin", "upload"
                        counts["missing"] += 1
                    else:
                        # from before ride modes were recorded: most likely an offline ride
                        tag, status, fix = "muted", "Not on Garmin — probably an offline ride", "upload_unsure"
                        counts["offline"] += 1
                if not start:
                    status += "  (no start time in FIT)"
                iid = self.tree.insert("", "end", values=(f"{when:%a %d %b  %H:%M}", src, garmin_txt, status), tags=(tag,))
                self.rows[iid] = {"ride": r, "fix": fix, "dup_ids": dup_ids,
                                  "on_garmin": None if garmin_acts is None else bool(matches)}
            # Garmin rides with no local file
            if garmin_acts is not None:
                for a in garmin_acts:
                    if a["_id"] in used or not a["_start"]:
                        continue
                    when = utc_to_local(a["_start"])
                    iid = self.tree.insert("", "end", values=(f"{when:%a %d %b  %H:%M}", "— no local file —",
                                                             f"{a['_name']}  [{a['_id']}]",
                                                             f"Garmin only ({(a['_maker'] or 'unknown').title()})"),
                                           tags=("muted",))
                    self.rows[iid] = {"ride": None}
                parts = [f"{counts['sync']} in sync"]
                for key, label in (("replace", "not replaced"), ("dup", "duplicate"), ("missing", "missing"),
                                   ("offline", "offline")):
                    if counts[key]:
                        parts.append(f"{counts[key]} {label}")
                self.summary.configure(text=" · ".join(parts) + f" · compared {datetime.datetime.now():%H:%M}")
            else:
                self.summary.configure(text="Click 'Compare with Garmin' to check sync status.")
            self._update_buttons()

        def fixable_rows(self, include_unsure: bool = False) -> list[str]:
            """Rows that need a fix. Never includes offline rides; 'unsure'
            (mode not recorded, probably offline) only if asked."""
            kinds = {"replace", "dedupe", "upload"} | ({"upload_unsure"} if include_unsure else set())
            return [iid for iid, row in self.rows.items() if row.get("fix") in kinds]

        def _garmin_client(self):
            """Token-only login: never triggers MFA."""
            from garminconnect import Garmin
            g = Garmin()
            g.login(tokenstore=sc.CFG["garmin_tokenstore"])
            try:
                g.client.dump(sc.CFG["garmin_tokenstore"])
            except Exception:
                pass
            return g

        def compare(self, quiet: bool = False, then=None) -> None:
            self.log("Comparing local rides with Garmin Connect…")

            def work():
                rides = sc.local_rides(30)
                g = self._garmin_client()
                acts = g.get_activities(0, 60) or []
                cutoff = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) -datetime.timedelta(days=30)
                out = []
                for a in acts:
                    type_key = (a.get("activityType") or {}).get("typeKey", "")
                    if "cycling" not in type_key and "virtual_ride" not in type_key and "ride" not in type_key:
                        continue
                    try:
                        start = datetime.datetime.strptime(a.get("startTimeGMT", ""), "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        start = None
                    if start and start < cutoff:
                        continue
                    maker = a.get("manufacturer")
                    out.append({"_id": str(a.get("activityId")), "_start": start,
                                "_name": a.get("activityName") or type_key,
                                "_maker": str(maker).upper() if maker else None})
                return rides, out

            def done(res, err):
                if err:
                    from garminconnect import GarminConnectAuthenticationError
                    if isinstance(err, GarminConnectAuthenticationError):
                        sc.record_token_check(False, f"Rejected while comparing: {str(err).splitlines()[0]}")
                        self.render_token()
                    if not quiet:
                        messagebox.showerror("Couldn't reach Garmin", str(err), parent=self)
                    return
                rides, acts = res
                self.populate(rides, acts)
                self.log(f"Compared {len(rides)} local ride(s) with {len(acts)} Garmin ride(s).")
                if then:
                    then()
            if "compare" in self.busy and then:
                self.after(3000, lambda: self.compare(quiet, then))  # one is running: try again shortly
                return
            self.bg("compare", work, done)

        def fix_selected(self, confirm: bool = True) -> None:
            picked = [self.rows[i] for i in self.tree.selection() if self.rows.get(i, {}).get("fix")]
            if not picked:
                return
            replace = [r["ride"] for r in picked if r["fix"] == "replace"]
            upload = [r["ride"] for r in picked if r["fix"] in ("upload", "upload_unsure")]
            unsure = [r["ride"] for r in picked if r["fix"] == "upload_unsure"]
            dedupe = [(r["ride"], r["dup_ids"]) for r in picked if r["fix"] == "dedupe"]
            parts = []
            if replace:
                parts.append(f"Replace {len(replace)} ride(s) where Garmin has Zwift's copy: make the device copy, "
                             "delete Zwift's copy, upload the device copy (same safe steps as the automatic sync).")
            if dedupe:
                parts.append(f"Remove duplicates for {len(dedupe)} ride(s): delete Zwift's copy where your device "
                             "copy is already on Garmin.")
            if upload:
                parts.append(f"Upload {len(upload)} ride(s) that aren't on Garmin at all. Only do this if they're "
                             "really missing, or you'll get duplicates.")
            if unsure:
                if not messagebox.askyesno(
                        "Are these your rides?",
                        f"{len(unsure)} of the selected ride(s) are from before the app recorded online/offline "
                        "mode, so they're probably OFFLINE rides — which aren't yours and shouldn't go on your "
                        "Garmin.\n\nOnly continue if you're sure they're your own online rides.\n\nContinue?",
                        icon="warning", default="no", parent=self):
                    return
            if confirm and not messagebox.askyesno("Fix selected rides?", "\n\n".join(parts) + "\n\nGo ahead?",
                                                   parent=self):
                return

            def run_replace(ride):
                self.log(f"Replacing {ride['name']} …")
                p = subprocess.Popen([console_python(), "-u", SYNC_SCRIPT, "--fit", ride["path"], "--quiet"],
                                     cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
                for line in p.stdout:
                    self.log("  " + line)
                return p.wait() == 0

            def run_upload(ride, g):
                self.log(f"Uploading {ride['name']} …")
                base, ext = os.path.splitext(ride["path"])
                path = f"{base}_modified{ext}"
                if not os.path.exists(path):
                    exe = sc.CFG["fit_file_faker_exe"]
                    if not os.path.exists(exe):
                        raise RuntimeError(f"fit-file-faker.exe not found at {exe}")
                    subprocess.run([exe, "--profile", sc.CFG["fit_file_faker_profile"], ride["path"]],
                                   check=True, capture_output=True, creationflags=NO_WINDOW)
                    if not os.path.exists(path):
                        raise RuntimeError(f"fit-file-faker ran but {path} was not created")
                g.upload_activity(path)
                name = os.path.basename(path)
                self.log(f"  uploaded {name}, checking that it's on Garmin (up to 3 minutes)…")
                status, new_id = sc.confirm_upload(g, ride["start_utc"], 100)
                if status == "found":
                    sc.record_run("ok", f"Manual upload from GUI: {name}, confirmed on Garmin", fit=ride["path"])
                    self.log(f"  on Garmin as {new_id}")
                    return
                problem = ("it never appeared on Garmin" if status == "missing"
                           else "couldn't check that it's on Garmin")
                sc.record_run("error" if status == "missing" else "unconfirmed",
                              f"Manual upload from GUI: {name} was sent, but {problem}", fit=ride["path"])
                raise RuntimeError(f"{name} was sent, but {problem}")

            def run_dedupe(ride, ids, g):
                for aid in ids:
                    self.log(f"Removing Zwift's duplicate {aid} of {ride['name']} …")
                    try:
                        g.delete_activity(aid)
                    except Exception as e:  # already gone counts as done
                        if "404" not in str(e) and "not found" not in str(e).lower():
                            raise
                sc.record_run("ok", f"Removed Zwift's duplicate of {ride['name']}", fit=ride["path"])

            def work():
                failed = []
                for ride in replace:
                    if not run_replace(ride):
                        failed.append(ride["name"])
                if dedupe:
                    g = self._garmin_client()
                    for ride, ids in dedupe:
                        try:
                            run_dedupe(ride, ids, g)
                        except Exception as e:
                            self.log(f"  delete failed: {e}")
                            failed.append(ride["name"])
                if upload:
                    g = self._garmin_client()
                    for ride in upload:
                        try:
                            run_upload(ride, g)
                        except Exception as e:
                            self.log(f"  upload failed: {e}")
                            failed.append(ride["name"])
                return failed

            def done(failed, err):
                if err or failed:
                    messagebox.showerror("Some rides weren't fixed",
                                         str(err) if err else "Check the log for:\n" + "\n".join(failed), parent=self)
                else:
                    self.log("All selected rides fixed.")
                self.render_last_run()
                self.render_token()
                self.after(3000, self.compare)
            self.bg("fix", work, done)

        def selected_rides(self) -> list[dict]:
            """Selected rows that have a local file ('Garmin only' rows don't)."""
            return [self.rows[i] for i in self.tree.selection() if self.rows.get(i, {}).get("ride")]

        def delete_selected(self) -> None:
            picked = self.selected_rides()
            if not picked or self.busy & {"fix", "sync", "delete"}:
                return
            paths = [r["ride"]["path"] for r in picked]
            names = [r["ride"]["name"] for r in picked]
            shown = "\n".join(f"• {n}" for n in names[:10]) + (f"\n• … and {len(names) - 10} more"
                                                             if len(names) > 10 else "")
            msg = (f"Move {len(names)} ride file(s) to the Recycle Bin, with any device copies?\n\n{shown}\n\n"
                   "Garmin Connect isn't touched: a ride that's on Garmin stays there and will show here as "
                   "'Garmin only'.")
            not_there = sum(r["on_garmin"] is False for r in picked)
            unknown = sum(r["on_garmin"] is None for r in picked)
            if not_there:
                msg += f"\n\n⚠ {not_there} of these aren't on Garmin."
            if unknown:
                msg += f"\n\n⚠ {unknown} of these haven't been compared with Garmin yet, so they may not be there."
            if not messagebox.askyesno("Delete ride files?", msg, icon="warning", default="no", parent=self):
                return

            def done(files, err):
                if err:
                    messagebox.showerror("Couldn't delete", str(err), parent=self)
                else:
                    self.log(f"Moved {len(files)} file(s) to the Recycle Bin: {', '.join(names)}")
                # drop the rows now, in case Garmin can't be reached for the compare below
                for iid, row in list(self.rows.items()):
                    if row.get("ride") and not os.path.exists(row["ride"]["path"]):
                        self.tree.delete(iid)
                        del self.rows[iid]
                self._update_buttons()
                # passing `then` makes it wait for a compare already under way, which
                # may have listed the files before they were deleted
                self.compare(quiet=True, then=lambda: None)
            self.bg("delete", lambda: sc.recycle_rides(paths), done)

        # ---------- settings / scheduler ----------
        def settings_dialog(self) -> None:
            d = self.toplevel("Settings")
            f = ttk.Frame(d, padding=14)
            f.pack(fill="both", expand=True)
            vars_ = {}
            for i, (key, label) in enumerate(sc.CONFIG_LABELS.items()):
                ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3)
                if key == "start_in_tray" or isinstance(sc.DEFAULTS[key], bool):
                    v = tk.BooleanVar(value=start_in_tray_setting() if key == "start_in_tray" else bool(sc.CFG[key]))
                    ttk.Checkbutton(f, variable=v).grid(row=i, column=1, sticky="w")
                else:
                    v = tk.StringVar(value=str(sc.CFG[key]))
                    ttk.Entry(f, textvariable=v, width=70).grid(row=i, column=1, sticky="we", padx=(8, 0))
                vars_[key] = v
            ttk.Label(f, text=f"Saved to {sc.CONFIG_FILE}\nThe sync script reads the same file.",
                      style="Small.TLabel").grid(row=99, column=0, columnspan=2, sticky="w", pady=(10, 0))

            def test_alert():
                save(close=False)
                sc.notify("Test alert from Zwift-Garmin Sync.")
                self.log("Sent test alert.")

            def save(close=True):
                for k, v in vars_.items():
                    if k == "start_in_tray" and v.get() == start_in_tray_setting():
                        continue  # untouched: don't turn "not chosen yet" into a choice
                    sc.CFG[k] = v.get()
                self.tray_var.set(start_in_tray_setting())
                sc.save_config(sc.CFG)
                self.log("Settings saved.")
                if close:
                    d.destroy()
                    self.refresh_local()

            bf = ttk.Frame(f)
            bf.grid(row=100, column=0, columnspan=2, sticky="e", pady=(10, 0))
            ttk.Button(bf, text="Cancel", command=d.destroy).pack(side="right")
            ttk.Button(bf, text="Save", command=save).pack(side="right", padx=6)
            ttk.Button(bf, text="Send test alert", command=test_alert).pack(side="right")
            lf = ttk.Frame(f)
            lf.grid(row=100, column=0, sticky="w", pady=(10, 0))
            ttk.Button(lf, text="📱 Phone alerts…",
                       command=lambda: self.phone_alerts_dialog(on_set=vars_["ntfy_url"].set)).pack(side="left")
            ttk.Button(lf, text="Tidy up now", command=lambda: self.tidy(quiet=False)).pack(side="left", padx=6)

        def phone_alerts_dialog(self, on_set=None) -> None:
            """Sets up ntfy push alerts: a private random topic + QR code to
            subscribe from the ntfy phone app."""
            import secrets
            url = (sc.CFG.get("ntfy_url") or "").strip()
            if not url or "YOUR_TOPIC" in url:
                url = f"https://ntfy.sh/zwift-garmin-{secrets.token_hex(8)}"
            topic = url.rstrip("/").rsplit("/", 1)[-1]
            server = url.rstrip("/").rsplit("/", 1)[0]

            d = self.toplevel("Phone alerts")
            d.resizable(False, False)
            f = ttk.Frame(d, padding=16)
            f.pack()
            ttk.Label(f, text="Get alerts on your phone", style="Head.TLabel").grid(row=0, column=0, columnspan=2,
                                                                                  sticky="w")
            steps = ("1.  Install the free ntfy app (Play Store / App Store).\n"
                     "2.  In the app tap  +  (Subscribe to topic), and either scan this code\n"
                     "     or type the topic name below. Leave the server as ntfy.sh.\n"
                     "3.  Click Save & send test — your phone should buzz.\n\n"
                     "The topic name is random, so only someone who knows it can read your alerts.\n"
                     "Failures (like the Garmin login failing) arrive as high priority.")
            ttk.Label(f, text=steps, justify="left").grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 10))
            qr_box = ttk.Label(f)
            qr_box.grid(row=2, column=0, rowspan=3, sticky="nw", padx=(0, 14))
            ttk.Label(f, text="Topic", style="Small.TLabel").grid(row=2, column=1, sticky="sw")
            tv = tk.StringVar(value=topic)
            ent = ttk.Entry(f, textvariable=tv, width=36, font=("Consolas", 11))
            ent.grid(row=3, column=1, sticky="nw")
            ttk.Label(f, text=server, style="Small.TLabel").grid(row=4, column=1, sticky="nw")

            def show_qr():
                try:
                    import qrcode
                    from PIL import ImageTk
                except ImportError:
                    qr_box.configure(text="(QR code needs the 'qrcode' package)")
                    ttk.Button(f, text="Install QR support", command=install_qr).grid(row=5, column=0, sticky="w")
                    return
                img = qrcode.make(f"{server}/{tv.get().strip()}", box_size=5, border=2).get_image()
                self._qr_img = ImageTk.PhotoImage(img.convert("RGB"))
                qr_box.configure(image=self._qr_img, text="")

            def install_qr():
                def work():
                    r = subprocess.run([console_python(), "-m", "pip", "install", "--disable-pip-version-check",
                                        "qrcode"], capture_output=True, text=True, timeout=300, creationflags=NO_WINDOW)
                    if r.returncode != 0:
                        raise RuntimeError((r.stderr or r.stdout).strip()[-600:])
                    import importlib
                    import site
                    try:
                        site.addsitedir(site.getusersitepackages())
                    except Exception:
                        pass
                    importlib.invalidate_caches()

                def done(_, err):
                    if err:
                        messagebox.showerror("Couldn't install", str(err), parent=d)
                    else:
                        show_qr()
                self.bg("qr-install", work, done)

            def save_and_test():
                t = tv.get().strip()
                if not t or "/" in t or " " in t:
                    messagebox.showerror("Topic", "The topic can't be empty or contain spaces or slashes.", parent=d)
                    return
                sc.CFG["ntfy_url"] = f"{server}/{t}"
                sc.save_config(sc.CFG)
                if on_set:
                    try:
                        on_set(sc.CFG["ntfy_url"])
                    except tk.TclError:
                        pass  # settings window already closed
                ok = sc.send_ntfy("Phone alerts are working. You'll hear from me if Garmin needs attention.",
                                  "Zwift -> Garmin Sync")
                self.log("Phone alerts saved; " + ("test sent." if ok else "test FAILED to send."))
                if ok:
                    messagebox.showinfo("Phone alerts", "Saved. A test alert was sent: check your phone.", parent=d)
                else:
                    messagebox.showerror("Phone alerts", "Saved, but the test couldn't be sent. Check the "
                                         "internet connection and try again.", parent=d)

            def turn_off():
                sc.CFG["ntfy_url"] = ""
                sc.save_config(sc.CFG)
                if on_set:
                    try:
                        on_set("")
                    except tk.TclError:
                        pass
                self.log("Phone alerts turned off.")
                d.destroy()

            tv.trace_add("write", lambda *_: show_qr())
            bf = ttk.Frame(f)
            bf.grid(row=6, column=0, columnspan=2, sticky="e", pady=(14, 0))
            ttk.Button(bf, text="Close", command=d.destroy).pack(side="right")
            ttk.Button(bf, text="Save & send test", command=save_and_test).pack(side="right", padx=6)
            if (sc.CFG.get("ntfy_url") or "").strip():
                ttk.Button(bf, text="Turn off", command=turn_off).pack(side="right")
            show_qr()

    # One copy at a time: a second launch just brings the running one
    # forward (it may be hidden in the tray). Retries briefly so a restart
    # after an update can take over from the instance that's closing.
    import time
    lock = sc.FileLock(".gui.lock")
    show_flag = os.path.join(sc.data_dir(), ".gui_show")
    tries = 20 if "--after-update" in sys.argv else 1
    for i in range(tries):
        if lock.acquire():
            break
        if i + 1 < tries:
            time.sleep(0.5)
    else:
        if "--tray" in sys.argv:  # a second startup entry: already running, leave it hidden
            return
        try:
            with open(show_flag, "w"):
                pass
        except OSError:
            pass
        return
    try:
        os.remove(show_flag)  # left over from a copy that closed before reading it
    except OSError:
        pass
    try:
        App().mainloop()
    finally:
        lock.release()


if __name__ == "__main__":
    if "--check-token" in sys.argv:
        sys.exit(headless_check())
    if "--watch" in sys.argv:
        sys.exit(watch_loop())
    run_gui()
