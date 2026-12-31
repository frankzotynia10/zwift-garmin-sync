"""Opens the real app on Windows and checks what a user would see.

    python tests/windows_smoke.py delete | tray | tray-off

Works on a temporary copy of the app with its own settings, ride folder and
token folder, and never logs in to Garmin. "delete" leaves one small test
ride in the Recycle Bin.
"""

import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import traceback
import uuid
from tkinter import messagebox

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
case = sys.argv[1]
work = tempfile.mkdtemp(prefix="zgs-smoke-")
app_dir = os.path.join(work, "app")
rides = os.path.join(work, "rides")
os.makedirs(app_dir)
os.makedirs(rides)
for name in ("sync_common.py", "sync_gui.pyw", "garmin_replace_sync.py", "sync_icon.ico", "sync_icon.png"):
    shutil.copy(os.path.join(REPO, name), app_dir)

config = {"garmin_tokenstore": os.path.join(work, "data", "tokens"), "zwift_activities_dir": rides,
          "marker_file": os.path.join(work, "marker"), "windows_toast": False}
if case == "tray-off":
    config["start_in_tray"] = False
with open(os.path.join(app_dir, "sync_config.json"), "w", encoding="utf-8") as f:
    json.dump(config, f)

ride = f"smoke-{uuid.uuid4().hex}"
ride_files = [f"{ride}.fit", f"{ride}_modified.fit"]
for name in [*ride_files, "keep.fit"]:
    with open(os.path.join(rides, name), "wb") as f:
        f.write(b"x" * 2048)

errors: list[str] = []
tk.Tk.report_callback_exception = lambda self, *exc: errors.append("".join(traceback.format_exception(*exc)))
messagebox.askyesno = lambda *a, **k: True
messagebox.showerror = lambda title, text, **k: errors.append(f"{title}: {text}")


def wait_for(app: tk.Tk, what: str, test, timeout: float = 30) -> None:
    end = time.time() + timeout
    while not test():
        if errors or time.time() > end:
            raise AssertionError(f"{what}: " + ("\n".join(errors) or "timed out"))
        app.update()
        time.sleep(0.05)
    print("ok:", what)


def recycle_bin() -> str:
    """Original name and location of everything in the Recycle Bin."""
    ps = ("(New-Object -ComObject Shell.Application).NameSpace(10).Items() | "
          "ForEach-Object { $_.Name + ' ' + $_.Path }")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, text=True, timeout=60, check=True)
    return r.stdout


def row_for(app, name: str) -> list[str]:
    return [i for i, row in app.rows.items() if row.get("ride") and row["ride"]["name"] == name]


def checks(app: tk.Tk, *_) -> None:
    wait_for(app, "tray icon starts", lambda: app.tray is not None)
    wait_for(app, "rides are listed", lambda: row_for(app, f"{ride}.fit") and row_for(app, "keep.fit"))
    hidden = app.state() == "withdrawn"
    assert hidden == (case == "tray"), f"window state is {app.state()}"
    print("ok: window is", "hidden" if hidden else "open")

    if case == "delete":
        app.tree.selection_set(row_for(app, f"{ride}.fit"))
        app.update()
        app.btn_delete.invoke()
        wait_for(app, "ride leaves the list", lambda: not row_for(app, f"{ride}.fit"))
        assert os.listdir(rides) == ["keep.fit"], os.listdir(rides)
        found = recycle_bin().count(ride)
        assert found >= len(ride_files), f"Recycle Bin has {found} matching entries"
        print("ok: ride and device copy are in the Recycle Bin")

    end = time.time() + 5  # let start-up jobs finish, to catch late errors
    while time.time() < end:
        app.update()
        time.sleep(0.05)
    assert not errors, "\n".join(errors)
    app.destroy()
    finished.append(True)


finished: list[bool] = []
tk.Tk.mainloop = checks
sys.argv = ["sync_gui.pyw"] + (["--tray"] if case.startswith("tray") else [])
sys.path.insert(0, app_dir)
runpy.run_path(os.path.join(app_dir, "sync_gui.pyw"), run_name="__main__")
assert finished, "the app closed before it was checked"
print("PASS", case)
