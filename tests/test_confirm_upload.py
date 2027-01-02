"""Checks that a sync only reports success once the ride is on Garmin.
Uses a fake Garmin and temp files only; waits are skipped.

    python tests/test_confirm_upload.py
"""

import datetime
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync_common as sc

with mock.patch.object(sc, "garmin_email", return_value="rider@example.com"):
    import garmin_replace_sync as sync

START = datetime.datetime(2026, 12, 30, 10, 0, 0)


def activity(activity_id: int, maker: str | None, start: datetime.datetime = START, kind: str = "virtual_ride"):
    return {"activityId": activity_id, "manufacturer": maker, "activityType": {"typeKey": kind},
            "startTimeGMT": start.strftime("%Y-%m-%d %H:%M:%S")}


ZWIFT, DEVICE = activity(1, "ZWIFT"), activity(2, "GARMIN")


class FakeGarmin:
    """get_activities gives each answer in turn, then repeats the last one."""

    def __init__(self, *answers, upload_error: Exception | None = None) -> None:
        self.answers, self.upload_error = list(answers), upload_error
        self.deleted, self.uploads = [], 0

    def login(self, tokenstore=None) -> None:
        pass

    def get_activities(self, start, limit):
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def delete_activity(self, activity_id) -> None:
        self.deleted.append(activity_id)

    def upload_activity(self, path):
        self.uploads += 1
        if self.upload_error:
            raise self.upload_error
        return {}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        sleep = mock.patch("time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)


class ConfirmUpload(Case):
    def test_found_after_a_wait(self) -> None:
        self.assertEqual(sc.confirm_upload(FakeGarmin([], [ZWIFT], [DEVICE]), START), ("found", "2"))
        self.assertEqual(self.sleep.call_count, 2)

    def test_other_rides_and_zwifts_copy_do_not_count(self) -> None:
        later = activity(3, "GARMIN", START + datetime.timedelta(hours=2))
        run = activity(4, "GARMIN", kind="running")
        self.assertEqual(sc.confirm_upload(FakeGarmin([ZWIFT, later, run]), START), ("missing", None))

    def test_no_answer_is_unknown_not_missing(self) -> None:
        self.assertEqual(sc.confirm_upload(FakeGarmin(OSError("offline")), START), ("unknown", None))
        self.assertEqual(sc.confirm_upload(FakeGarmin([], OSError("offline")), START), ("unknown", None))

    def test_one_error_is_retried(self) -> None:
        self.assertEqual(sc.confirm_upload(FakeGarmin(OSError("504"), [DEVICE]), START), ("found", "2"))

    def test_ride_without_a_start_time_is_unknown(self) -> None:
        self.assertEqual(sc.confirm_upload(FakeGarmin([DEVICE]), None), ("unknown", None))


class WholeSync(Case):
    def run_sync(self, garmin: FakeGarmin):
        """Returns (recorded run, exit code, alerts)."""
        ride = os.path.join(self.dir, "ride.fit")
        with open(ride, "wb"):
            pass
        alerts: list[str] = []
        with (mock.patch.dict(sc.CFG, garmin_tokenstore=os.path.join(self.dir, "tokens")),
              mock.patch.object(sync, "Garmin", return_value=garmin),
              mock.patch.object(sync, "get_garmin_password", return_value="x"),
              mock.patch.object(sync, "get_fit_start_time", return_value=START),
              mock.patch.object(sync, "fake_fit_file", return_value="ride_modified.fit"),
              mock.patch.object(sync, "notify", alerts.append),
              mock.patch.object(sys, "argv", ["garmin_replace_sync.py", "--fit", ride])):
            sync.main()
            return sc.load_state()["last_run"], sync._exit_code, alerts

    def test_success_once_it_is_on_garmin(self) -> None:
        g = FakeGarmin([ZWIFT], [], [DEVICE])
        run, code, _ = self.run_sync(g)
        self.assertEqual((run["result"], code, g.deleted, g.uploads), ("ok", 0, ["1"], 1))

    def test_accepted_but_never_appears_alerts(self) -> None:
        run, code, alerts = self.run_sync(FakeGarmin([ZWIFT], []))
        self.assertEqual((run["result"], code, run["orphaned"]), ("error", 1, "ride_modified.fit"))
        self.assertIn("URGENT", alerts[0])

    def test_garmin_unreachable_afterwards_is_unconfirmed(self) -> None:
        run, code, alerts = self.run_sync(FakeGarmin([ZWIFT], OSError("offline")))
        self.assertEqual((run["result"], code, len(alerts)), ("unconfirmed", 1, 1))

    def test_upload_timeout_that_went_through_is_success(self) -> None:
        run, code, _ = self.run_sync(FakeGarmin([ZWIFT], [DEVICE], upload_error=OSError("504")))
        self.assertEqual((run["result"], code), ("ok", 0))

    def test_failed_upload_still_alerts(self) -> None:
        run, code, alerts = self.run_sync(FakeGarmin([ZWIFT], [], upload_error=OSError("500")))
        self.assertEqual((run["result"], code), ("error", 1))
        self.assertIn("upload failed", alerts[0])

    def test_already_replaced_is_left_alone(self) -> None:
        g = FakeGarmin([ZWIFT, DEVICE])
        run, code, _ = self.run_sync(g)
        self.assertEqual((run["result"], code, g.deleted, g.uploads), ("ok", 0, [], 0))


if __name__ == "__main__":
    unittest.main()
