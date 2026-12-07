import unittest
from datetime import datetime

from tools.chat_context.native_retry import BERLIN, select


class NativeRetryTest(unittest.TestCase):
    def test_metadata_gate(self):
        blocked = {"status": "blocked", "observed_updated_at": 1796000000}
        now = datetime(2026, 12, 3, 11, 30, tzinfo=BERLIN)
        queue = {name: blocked for name in ("same", "older", "newer", "missing", "unknown")}
        queue["archived"] = {"status": "updated"}
        self.assertEqual(select(queue, {
            "same": 1796000000000, "older": 1795999999, "newer": 1796000001,
            "unknown": None, "fresh": None,
        }, now), {
            "same": "defer_unchanged", "older": "defer_unchanged",
            "newer": "source_changed", "missing": "defer_unverified_timestamp",
            "unknown": "defer_unverified_timestamp", "fresh": "normal",
            "archived": "normal",
        })

    def test_monday_probes_have_a_shared_cap_and_preserve_backoff(self):
        now = datetime(2026, 12, 7, 11, 30, tzinfo=BERLIN)
        queue = {name: {"status": "blocked"} for name in ("a", "b", "c", "already", "backoff")}
        queue["already"]["last_attempt"] = "2026-12-07T10:00:00+01:00"
        queue["backoff"]["retry_after"] = "2026-12-08T10:00:00+01:00"
        self.assertEqual([k for k, v in select(queue, {}, now).items() if v == "weekly_probe"], ["a"])
        del queue["already"]
        self.assertEqual([k for k, v in select(queue, {}, now).items() if v == "weekly_probe"], ["a", "b"])
