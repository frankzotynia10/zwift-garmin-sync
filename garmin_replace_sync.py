"""
garmin_replace_sync.py

Purpose: after an ONLINE Zwift ride, find the activity Zwift's native
Garmin Connect integration auto-uploaded, delete it, then upload a
device-spoofed copy of the local .fit file in its place -- so the ride
counts toward Garmin Challenges/badges without leaving a duplicate.

Fires automatically via the AHK "Zwift Online" hotkey after Zwift
closes -- nobody is watching this run, so it has to fail safe.

SAFETY (v2 -- after the 2026-09-20 garmin_backfill_replace.py incident
where the same delete-before-fake ordering deleted 4 real activities
with no replacement uploaded):
  - fit-file-faker runs FIRST, on the local file, before Garmin is
    touched at all, and its output is verified to exist. If it fails
    for any reason (including fit-file-faker not being found -- it's
    now invoked by hardcoded full path, not PATH lookup), the script
    bails immediately. Nothing is deleted from Garmin.
  - Only after the fake is confirmed does it poll Garmin for the
    Zwift-synced activity and delete it.
  - Delete retries with backoff and treats a "not found" response as
    success (handles Garmin returning a timeout on a delete that
    actually went through server-side).
  - Upload retries with backoff too -- this is the one moment where
    failure is genuinely bad, since the original is already gone by
    then.
  - After the upload it looks for the device copy on Garmin, and only
    reports success once it's there. Garmin accepts a file before
    processing it, so a clean upload call doesn't prove the ride arrived.
  - If the upload fails after retries or the ride never shows up, an
    ntfy alert fires with the local file path so it's a quick manual
    repair, not a mystery.

Status/alerts: every outcome is written to .sync_state.json (next to
the token folder) for sync_gui.py, and login failures are caught and
alerted instead of crashing the script.

Credentials: password is pulled from Windows Credential Manager via
`keyring`, never stored in this file. Set it once (see
garmin_pipeline_test.py's docstring), and run that test script
interactively at least once before wiring this into the hotkey --
that's the run that handles MFA and caches the session token this
script reads silently on every future run.

Cutoff for "new" files: reads the mtime of a marker file the AHK
"Zwift Online" hotkey drops right before launching Zwift
(C:\\scripts\\.zwift_online_marker). Falls back to "last hour" if the
marker is missing so this still works when run manually.

Requires (pip install):
    garminconnect
    fitparse
    keyring
"""

import datetime
import glob
import os
import subprocess
import sys
import time

import fitparse
from garminconnect import Garmin

from sync_common import (CFG, FileLock, confirm_upload, garmin_email, is_zwift_copy, matching_rides,
                         record_run, record_token_check, update_state)
from sync_common import notify as _notify

# ---- config ----------------------------------------------------------
# Values live in sync_common.DEFAULTS, overridable via sync_config.json
# (the GUI's Settings dialog writes that file).
GARMIN_EMAIL = garmin_email()  # from sync_config.json / Credential Manager, never in code
GARMIN_TOKENSTORE = CFG["garmin_tokenstore"]

MARKER_FILE = CFG["marker_file"]
ZWIFT_ACTIVITIES_DIR = CFG["zwift_activities_dir"]
FIT_FILE_FAKER_PROFILE = CFG["fit_file_faker_profile"]

# full path -- do not rely on PATH. This is what broke on
# 2026-09-20: PATH lookup silently failed and every fake step died
# with WinError 2, but only after the delete had already gone through.
FIT_FILE_FAKER_EXE = CFG["fit_file_faker_exe"]

POLL_INTERVAL_SEC = 20
POLL_MAX_ATTEMPTS = 15        # ~5 minutes total before giving up

DELETE_RETRY_ATTEMPTS = 3
RETRY_WAIT_SEC = 5



def get_garmin_password() -> str:
    import keyring
    if not GARMIN_EMAIL:
        raise RuntimeError("Garmin email not set -- open the Zwift-Garmin Sync app and use Re-login to Garmin")
    pw = keyring.get_password("garmin", GARMIN_EMAIL)
    if not pw:
        raise RuntimeError(
            "Garmin password not found in Windows Credential Manager. Run:\n"
            f'  py -c "import keyring; keyring.set_password(\'garmin\', \'{GARMIN_EMAIL}\', \'YOUR_PASSWORD\')"'
        )
    return pw


def notify(message: str) -> None:
    # ntfy (if configured in sync_config.json) + Windows toast
    _notify(message)


def get_cutoff_timestamp() -> float:
    if os.path.exists(MARKER_FILE):
        return os.path.getmtime(MARKER_FILE)
    print("[warn] no marker file found, falling back to 'anything in the last hour'")
    return time.time() - 3600


def is_original_ride(path: str) -> bool:
    """Skip our own fit-file-faker output (*_modified.fit) and Zwift's
    temp file for a ride still in progress. Picking either of those up
    is what produced *_modified_modified.fit on 2026-12-03."""
    name = os.path.basename(path).lower()
    return not (name.endswith("_modified.fit") or name.startswith("inprogressactivity"))


def newest_fit_file(after_timestamp: float) -> str | None:
    candidates = glob.glob(os.path.join(ZWIFT_ACTIVITIES_DIR, "*.fit"))
    candidates = [f for f in candidates if is_original_ride(f) and os.path.getmtime(f) > after_timestamp]
    if not candidates:
        return None
    return max(candidates, key=os.path.getmtime)


def get_fit_start_time(fit_path: str) -> datetime.datetime | None:
    fitfile = fitparse.FitFile(fit_path)
    for record in fitfile.get_messages("session"):
        for field in record:
            if field.name == "start_time" and field.value is not None:
                return field.value
    return None


def fake_fit_file(fit_path: str) -> str:
    """Runs fit-file-faker and verifies the output actually exists.
    Raises on any failure -- caller must NOT touch Garmin unless this
    returns successfully."""
    if not os.path.exists(FIT_FILE_FAKER_EXE):
        raise RuntimeError(f"fit-file-faker.exe not found at {FIT_FILE_FAKER_EXE}")
    subprocess.run(
        [FIT_FILE_FAKER_EXE, "--profile", FIT_FILE_FAKER_PROFILE, fit_path],
        check=True,
    )
    base, ext = os.path.splitext(fit_path)
    modified = f"{base}_modified{ext}"
    if not os.path.exists(modified):
        raise RuntimeError(f"fit-file-faker ran but no output file appeared at {modified}")
    return modified


ALREADY_REPLACED = "already-replaced"


def find_zwift_activity(garmin: Garmin, ride_start: datetime.datetime,
                        attempts: int = POLL_MAX_ATTEMPTS, search_limit: int = 5) -> str | None:
    """Polls Garmin for the activity Zwift's own integration auto-uploaded.
    Read-only -- does NOT delete anything.

    Only an activity whose manufacturer is ZWIFT is returned. If the
    matching ride on Garmin is already a device copy (manufacturer is
    anything else), returns ALREADY_REPLACED so the caller does nothing
    -- before this check, re-running the sync deleted the device copy
    and uploaded it again."""
    for attempt in range(attempts):
        zwift_id = None
        for act in matching_rides(garmin.get_activities(0, search_limit), ride_start):
            activity_id = str(act["activityId"])
            print(f"[match] activityId={activity_id} start={act['startTimeGMT']} "
                  f"manufacturer={act.get('manufacturer') or '?'}")
            if not is_zwift_copy(act):
                return ALREADY_REPLACED
            zwift_id = zwift_id or activity_id
        if zwift_id:
            return zwift_id
        if attempt + 1 < attempts:
            print(f"[poll] attempt {attempt + 1}/{attempts}: no match yet, waiting {POLL_INTERVAL_SEC}s")
            time.sleep(POLL_INTERVAL_SEC)
    return None


def safe_delete(garmin: Garmin, activity_id: str) -> bool:
    """Deletes with retry. Treats a 'not found' style error as success,
    since Garmin sometimes times out (504) on a delete that actually
    went through server-side."""
    for attempt in range(1, DELETE_RETRY_ATTEMPTS + 1):
        try:
            garmin.delete_activity(activity_id)
            return True
        except Exception as e:
            msg = str(e).lower()
            if "404" in msg or "not found" in msg:
                return True  # already gone -- treat as success
            if attempt == DELETE_RETRY_ATTEMPTS:
                print(f"      delete failed after {DELETE_RETRY_ATTEMPTS} attempts: {e}")
                return False
            print(f"      delete attempt {attempt} failed ({e}), retrying in {RETRY_WAIT_SEC}s...")
            time.sleep(RETRY_WAIT_SEC)
    return False


def safe_upload(garmin: Garmin, fit_path: str) -> bool:
    """Retries the upload. This is the one moment where a failure is
    genuinely bad -- the original has already been deleted by now."""
    for attempt in range(1, DELETE_RETRY_ATTEMPTS + 1):
        try:
            result = garmin.upload_activity(fit_path)
            try:  # best-effort: remember the new id for the GUI's status view
                new_id = result.json()["detailedImportResult"]["successes"][0]["internalId"]
            except Exception:
                try:
                    new_id = result["detailedImportResult"]["successes"][0]["internalId"]
                except Exception:
                    new_id = None
            if new_id:
                update_state(last_uploaded_id=str(new_id))
            return True
        except Exception as e:
            if attempt == DELETE_RETRY_ATTEMPTS:
                print(f"      upload failed after {DELETE_RETRY_ATTEMPTS} attempts: {e}")
                return False
            print(f"      upload attempt {attempt} failed ({e}), retrying in {RETRY_WAIT_SEC}s...")
            time.sleep(RETRY_WAIT_SEC)
    return False


class MfaRequired(RuntimeError):
    pass


def _mfa_fallback():
    raise MfaRequired("MFA required but running unattended")


_exit_code = 0


def _finish(result: str, message: str, alert: str | None = None, **extra) -> None:
    """Records the outcome for the GUI, and sends the alert if given."""
    global _exit_code
    _exit_code = 1 if result in ("error", "unconfirmed") else 0  # the GUI's "Fix selected" reads this
    record_run(result, message, **extra)
    if alert:
        notify(alert)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Replace Zwift's Garmin upload with a device copy.")
    ap.add_argument("--fit", help="replace this specific ride instead of the newest one since the marker")
    ap.add_argument("--quiet", action="store_true", help="no toast/ntfy alerts (used when run from the GUI)")
    args = ap.parse_args()
    if args.quiet:
        global notify
        notify = lambda message: None  # noqa: E731

    if args.fit:
        # Manual repair of an older ride: Zwift's copy is already on
        # Garmin (or isn't), so don't poll -- look once, further back.
        fit_path = os.path.abspath(args.fit)
        if not os.path.exists(fit_path) or not is_original_ride(fit_path):
            print(f"[error] not an original Zwift ride file: {fit_path}")
            _finish("error", f"Not an original Zwift ride file: {fit_path}")
            return
        attempts, search_limit = 1, 100
    else:
        fit_path = newest_fit_file(get_cutoff_timestamp())
        attempts, search_limit = POLL_MAX_ATTEMPTS, 5
    if not fit_path:
        print("[error] no new .fit file found -- was this an online ride?")
        _finish("warn", "No new Zwift .fit file found, nothing done.",
                "Garmin replace-sync: no new Zwift .fit file found, nothing done.")
        return

    ride_start = get_fit_start_time(fit_path)
    if not ride_start:
        print("[error] could not read start_time from FIT file")
        _finish("error", f"Couldn't parse start time from {fit_path}",
                f"Garmin replace-sync: couldn't parse start time from {fit_path}", fit=fit_path)
        return

    # Step 1: fake FIRST, before touching Garmin at all. If this fails,
    # nothing on Garmin is touched -- the original Zwift-synced upload
    # (if it lands) just stays as-is, same as before this automation existed.
    try:
        print(f"[fake] processing {fit_path}...")
        modified_path = fake_fit_file(fit_path)
        print(f"[fake] OK -> {modified_path}")
    except Exception as e:
        print(f"[error] fake step failed, Garmin untouched: {e}")
        _finish("error", f"Fake step failed ({e}); Garmin untouched.",
                f"Garmin replace-sync: fake step failed ({e}) -- ride NOT modified, still shows as Zwift-synced.",
                fit=fit_path)
        return

    # Login. Any failure here (expired refresh token -> MFA needed, bad
    # password, rate limit, network) used to crash the script with no
    # alert. Now it's caught, recorded, and alerted. Garmin is untouched
    # at this point, so the Zwift-synced copy simply stays as-is.
    try:
        garmin = Garmin(GARMIN_EMAIL, get_garmin_password(), prompt_mfa=_mfa_fallback)
        garmin.login(tokenstore=GARMIN_TOKENSTORE)
    except Exception as e:
        reason = "session expired, MFA needed" if isinstance(e, MfaRequired) else (str(e).splitlines() or [type(e).__name__])[0]
        print(f"[error] Garmin login failed: {reason}")
        record_token_check(False, f"Login failed during sync: {reason}")
        _finish("error", f"Garmin login failed ({reason}); ride left as Zwift-synced.",
                f"Garmin login FAILED ({reason}). Open the Zwift-Garmin Sync app and click 'Re-login to Garmin', "
                f"then 'Run sync now'.", fit=fit_path)
        return
    record_token_check(True, "Login OK during sync.")

    # Step 2: find (read-only) the Zwift-synced activity on Garmin
    activity_id = find_zwift_activity(garmin, ride_start, attempts, search_limit)
    if activity_id == ALREADY_REPLACED:
        print("[skip] Garmin already has a device copy of this ride -- nothing deleted or uploaded")
        _finish("ok", f"Already in sync: Garmin has a device copy of {os.path.basename(fit_path)}.", fit=fit_path)
        return
    if not activity_id:
        print("[error] never found the Zwift-synced activity on Garmin Connect")
        _finish("warn", "Zwift's auto-sync never appeared on Garmin; nothing deleted.",
                "Garmin replace-sync: gave up waiting for Zwift's auto-sync to appear -- check Garmin Connect manually.",
                fit=fit_path)
        return

    # Step 3: delete, with retry/504-tolerance
    print(f"[delete] removing activityId={activity_id}...")
    if not safe_delete(garmin, activity_id):
        print("[error] delete failed after retries -- original left in place, nothing uploaded")
        _finish("error", f"Delete failed for {activity_id}; original left in place.",
                f"Garmin replace-sync: delete failed for activityId={activity_id} -- ride still shows as Zwift-synced, nothing done.",
                fit=fit_path, activity_id=activity_id)
        return

    # Step 4: upload the replacement, with retry
    print(f"[upload] uploading {modified_path}...")
    uploaded = safe_upload(garmin, modified_path)

    # Step 5: check it arrived. Also after a failed upload: a timeout can
    # hide an upload that went through, and uploading it again by hand
    # would only leave a duplicate.
    print("[verify] looking for the device copy on Garmin...")
    status, new_id = confirm_upload(garmin, ride_start, max(search_limit, 20))
    if status != "found" and not uploaded:
        print("[error] upload failed after retries -- activity is ORPHANED, needs manual repair")
        _finish("error", f"URGENT: deleted {activity_id} but upload failed. Upload {modified_path} manually.",
                f"Garmin replace-sync: URGENT -- deleted activityId={activity_id} but upload failed after retries. "
                f"Manually upload {modified_path} to Garmin Connect.",
                fit=fit_path, activity_id=activity_id, orphaned=modified_path)
        return

    if status == "missing":
        print("[error] upload was accepted but the ride never appeared on Garmin -- needs manual repair")
        _finish("error", f"URGENT: deleted {activity_id} and uploaded the device copy, but it never appeared on "
                         f"Garmin. Check Garmin Connect, and upload {modified_path} if the ride isn't there.",
                f"Garmin replace-sync: URGENT -- upload FAILED to appear on Garmin after deleting "
                f"activityId={activity_id}. Check Garmin Connect, and upload {modified_path} if the ride isn't there.",
                fit=fit_path, activity_id=activity_id, orphaned=modified_path)
        return
    if status == "unknown":
        print("[warn] uploaded, but couldn't ask Garmin whether the ride arrived")
        _finish("unconfirmed", f"Uploaded the device copy, but couldn't check that it's on Garmin. Check Garmin "
                               f"Connect, and upload {modified_path} if the ride isn't there.",
                f"Garmin replace-sync: uploaded the ride, but the check that it arrived FAILED. Check Garmin "
                f"Connect, and upload {modified_path} if the ride isn't there.",
                fit=fit_path, activity_id=activity_id, orphaned=modified_path)
        return

    update_state(last_uploaded_id=new_id)
    print(f"[done] replaced Zwift-synced activity with {modified_path} (activityId={new_id})")
    _finish("ok", f"Replaced Zwift-synced activity {activity_id} with device copy {new_id}, confirmed on Garmin.",
            "Garmin replace-sync: done -- ride now shows as a real device, should count toward Challenges.",
            fit=fit_path, activity_id=activity_id)


if __name__ == "__main__":
    # Only one sync at a time: the auto-sync watcher and the AHK hotkey
    # can both fire when Zwift closes. Overlapping runs could both
    # delete + upload and leave a duplicate. The second one just exits;
    # if it runs later instead, the device-copy check makes it a no-op.
    lock = FileLock(".sync.lock")
    if not lock.acquire():
        print("[skip] another sync is already running -- exiting")
        sys.exit(0)
    try:
        main()
    finally:
        lock.release()
    sys.exit(_exit_code)
