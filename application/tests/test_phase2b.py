"""Tests for Phase 2 remainder: cron schedules, search filters, share/API token helpers."""

import hashlib
import unittest
from datetime import datetime

from application.services.search_filters import (
    describe_filters,
    filter_query_params,
    filter_query_string,
    filters_from_args,
    safe_next_url,
)

try:
    from application.services.scheduler_service import (
        cron_next_after,
        next_run_time,
        next_schedule_run,
        parse_cron,
    )
    from application.services.api_token_service import ApiTokenService
    from application.services.share_service import ShareService, public_report

    HAVE_BACKEND_DEPS = True
except Exception:  # pymongo is only installed in the container image
    HAVE_BACKEND_DEPS = False


class SearchFilterTests(unittest.TestCase):
    def test_filters_from_args_sanitizes(self):
        filters = filters_from_args(
            {"status": "Alive", "label": "News ", "batch": "6b2f69004049eea0e4a85ca1", "since": "7", "depth": "2", "bogus": "x"}
        )
        self.assertEqual(filters, {"status": "alive", "label": "news", "batch": "6b2f69004049eea0e4a85ca1", "since_days": 7, "depth_max": 2})

    def test_invalid_values_ignored(self):
        self.assertEqual(filters_from_args({"status": "dead", "batch": "not-hex", "since": "-3", "depth": "x"}), {})
        self.assertEqual(filters_from_args({"status": "", "label": "   "}), {})

    def test_query_roundtrip_and_describe(self):
        filters = {"status": "alive", "label": "news", "batch": "6b2f69004049eea0e4a85ca1", "since_days": 30, "depth_max": 1}
        params = filter_query_params(filters)
        self.assertEqual(params, {"status": "alive", "label": "news", "batch": "6b2f69004049eea0e4a85ca1", "since": "30", "depth": "1"})
        self.assertEqual(filters_from_args(params), filters)
        self.assertIn("status=alive", filter_query_string(filters))
        text = describe_filters(filters)
        self.assertIn("alive only", text)
        self.assertIn("depth ≤ 1", text)
        self.assertEqual(describe_filters({}), "no filters")
        self.assertEqual(filter_query_string({}), "")

    def test_safe_next_url(self):
        self.assertEqual(safe_next_url("/saved/?x=1", "/fallback"), "/saved/?x=1")
        self.assertEqual(safe_next_url("https://evil.example/", "/fallback"), "/fallback")
        self.assertEqual(safe_next_url("//evil.example/x", "/fallback"), "/fallback")
        self.assertEqual(safe_next_url("/\\evil.example", "/fallback"), "/fallback")
        self.assertEqual(safe_next_url("/ok\r\nSet-Cookie: x", "/fallback"), "/fallback")
        self.assertEqual(safe_next_url("", "/fallback"), "/fallback")


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class CronTests(unittest.TestCase):
    def test_parse_valid_and_invalid(self):
        parsed = parse_cron("*/15 2-4 1,15 * 1-5")
        self.assertEqual(sorted(parsed["minute"]), [0, 15, 30, 45])
        self.assertEqual(sorted(parsed["hour"]), [2, 3, 4])
        self.assertEqual(sorted(parsed["dom"]), [1, 15])
        self.assertFalse(parsed["dom_star"])
        self.assertFalse(parsed["dow_star"])
        for bad in ("", "bad", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 9", "*/0 * * * *"):
            self.assertIsNone(parse_cron(bad), bad)

    def test_cron_next_daily(self):
        now = datetime(2026, 1, 2, 4, 0, 0)  # after 03:00
        self.assertEqual(cron_next_after("0 3 * * *", now), datetime(2026, 1, 3, 3, 0, 0))
        self.assertEqual(cron_next_after("0 3 * * *", datetime(2026, 1, 2, 2, 59, 0)), datetime(2026, 1,2, 3, 0, 0))

    def test_cron_next_steps_and_lists(self):
        now = datetime(2026, 1, 2, 10, 7, 0)
        self.assertEqual(cron_next_after("*/15 * * * *", now), datetime(2026, 1, 2, 10, 15, 0))
        self.assertEqual(cron_next_after("5/15 * * * *", now), datetime(2026, 1, 2, 10, 20, 0))
        self.assertEqual(cron_next_after("0 1,13 * * *", datetime(2026, 1, 2, 13, 0, 0)), datetime(2026, 1, 3, 1, 0, 0))

    def test_cron_range_with_step(self):
        parsed = parse_cron("1-10/2 * * * *")
        self.assertEqual(sorted(parsed["minute"]), [1, 3, 5, 7, 9])
        self.assertEqual(cron_next_after("0 9-17/4 * * *", datetime(2026, 1, 2, 10, 0, 0)), datetime(2026, 1, 2, 13, 0, 0))
        self.assertIsNone(parse_cron("10-5 * * * *"))

    def test_cron_next_weekday_and_sunday(self):
        # 2026-01-02 is a Friday; next Sunday is 2026-01-04.
        self.assertEqual(cron_next_after("0 0 * * 0", datetime(2026, 1, 2, 12, 0, 0)), datetime(2026, 1, 4, 0, 0, 0))
        self.assertEqual(cron_next_after("0 0 * * 7", datetime(2026, 1, 2, 12, 0, 0)), datetime(2026, 1, 4, 0, 0, 0))
        # Weekdays only: Friday after 10:00 -> Monday 2026-01-05 09:00.
        self.assertEqual(cron_next_after("0 9 * * 1-5", datetime(2026, 1, 2, 10, 0, 0)), datetime(2026, 1, 5, 9, 0, 0))

    def test_cron_next_month_skip(self):
        self.assertEqual(cron_next_after("0 0 1 3 *", datetime(2026, 1, 15, 0, 0, 0)), datetime(2026, 3, 1, 0, 0, 0))
        self.assertEqual(cron_next_after("30 19 31 12 *", datetime(2026, 1, 1, 0, 0, 0)), datetime(2026, 12, 31, 19, 30, 0))

    def test_next_schedule_run_prefers_cron(self):
        now = datetime(2026, 1, 2, 4, 0, 0)
        schedule = {"cron_expression": "0 3 * * *", "interval_minutes": 15}
        self.assertEqual(next_schedule_run(schedule, now), datetime(2026, 1, 3, 3, 0, 0))
        interval_only = {"cron_expression": None, "interval_minutes": 15}
        self.assertEqual(next_schedule_run(interval_only, now), datetime(2026, 1, 2, 4, 15, 0))
        self.assertEqual(next_run_time(now, 0), datetime(2026, 1, 2, 4, 1, 0))


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class TokenHashTests(unittest.TestCase):
    def test_share_and_api_token_hashes(self):
        raw = "ps_example-token"
        self.assertEqual(ShareService.hash_token(raw), hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(ApiTokenService.hash_token("pk_x"), hashlib.sha256(b"pk_x").hexdigest())
        self.assertNotEqual(ShareService.hash_token("a"), ShareService.hash_token("b"))

    def test_public_report_strips_internal_fields(self):
        report = {
            "batch": {
                "_id": "abc", "label": "x", "status": "completed", "submitted_by": "api:pk_123",
                "requeue_of": "old", "schedule_id": "s1", "watchlist_id": "w1", "error": "boom", "source": "studio",
                "policy": {"target_depth": 0}, "labels": ["a"],
            },
            "stats": {"pages_done": 1}, "hosts": [], "edges": {"total": 0, "by_kind": []}, "recent_jobs": [],
        }
        safe = public_report(report)
        self.assertEqual(safe["batch"]["label"], "x")
        self.assertEqual(safe["batch"]["policy"], {"target_depth": 0})
        for key in ("submitted_by", "requeue_of", "schedule_id", "watchlist_id", "error", "source"):
            self.assertNotIn(key, safe["batch"])
        self.assertIn("submitted_by", report["batch"])  # input not mutated
        self.assertIsNone(public_report(None))


if __name__ == "__main__":
    unittest.main()
