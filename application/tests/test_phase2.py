"""Tests for Phase 2: alerts, schedules, watchlists, exports and seed helpers."""

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

ONION_A = "http://" + "a" * 56 + ".onion/x"
ONION_B = "http://" + "b" * 56 + ".onion/y"
HOST_A = "a" * 56 + ".onion"
HOST_B = "b" * 56 + ".onion"

try:
    from bson import ObjectId

    from application.services.export_service import (
        BATCH_EXPORT_COLUMNS,
        JOB_EXPORT_COLUMNS,
        batch_export_fields,
        csv_line,
        job_export_fields,
    )
    from application.services.scheduler_service import next_run_time
    from application.services.seed_service import canonical_seed_targets
    from application.services.watch_service import build_watch_policy, classify_change, is_alive

    HAVE_BACKEND_DEPS = True
except Exception:  # pymongo is only installed in the container image
    HAVE_BACKEND_DEPS = False


def _alert_settings(**overrides):
    values = {
        "ALERT_WEBHOOK_URL": "",
        "ALERT_TELEGRAM_BOT_TOKEN": "",
        "ALERT_TELEGRAM_CHAT_ID": "",
        "ALERT_EMAIL_RESEND_KEY": "",
        "ALERT_EMAIL_FROM": "",
        "ALERT_EMAIL_TO": "",
        "PUBLIC_BASE_URL": "https://poopak.example",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _batch():
    return {
        "_id": ObjectId(),
        "label": "Demo batch",
        "labels": ["news"],
        "status": "completed",
        "stop_reason": "frontier_empty",
        "error": None,
        "stats": {"pages_done": 4, "pages_failed": 1, "pages_skipped": 0, "enqueued": 5, "hosts_seen": 3, "hosts_new": 1, "hosts_down": 0, "links_found": 12, "onions_found": 3, "redirects_followed": 1},
    }


class AlertTests(unittest.TestCase):
    def test_batch_message_and_payload(self):
        from application.services.alert_service import batch_message, batch_payload

        batch = _batch()
        text = batch_message(batch, "batch.completed", base_url="https://poopak.example/")
        self.assertIn("batch.completed", text)
        self.assertIn("Demo batch", text)
        self.assertIn("4 ok / 1 failed", text)
        self.assertIn(f"https://poopak.example/dashboard/jobs/{batch['_id']}", text)
        payload = batch_payload(batch, "batch.completed", base_url="https://poopak.example")
        self.assertEqual(payload["event"], "batch.completed")
        self.assertEqual(payload["labels"], ["news"])
        self.assertIn("url", payload)

    def test_watchlist_message_and_payload(self):
        from application.services.alert_service import watchlist_message, watchlist_payload

        events = [{"url": ONION_A, "onion_host": HOST_A, "kind": "changed", "title_changed": True, "detail": "title changed"}] * 20
        watchlist = {"_id": ObjectId(), "name": "News onions", "labels": ["news"]}
        text = watchlist_message(watchlist, events, base_url="https://poopak.example")
        self.assertIn("watchlist changes (20)", text)
        self.assertIn(f"https://poopak.example/dashboard/watchlists/{watchlist['_id']}", text)
        self.assertIn("… and 5 more", text)
        payload = watchlist_payload(watchlist, events, base_url="https://poopak.example")
        self.assertEqual(payload["event_count"], 20)
        self.assertEqual(len(payload["events"]), 20)
        self.assertEqual(payload["events"][0]["kind"], "changed")

    def test_batch_payload_is_json_serializable(self):
        import json

        from application.services.alert_service import batch_payload

        batch = _batch()
        batch["finished_at"] = datetime(2026, 1, 2, 3, 4, 5)
        payload = batch_payload(batch, "batch.completed", base_url="https://poopak.example")
        encoded = json.dumps(payload)
        self.assertIn("2026-01-02T03:04:05Z", encoded)

    def test_webhook_only_when_configured(self):
        from application.services import alert_service

        with mock.patch.object(alert_service.requests, "post") as post:
            alert_service.notify_batch(_batch(), "batch.completed", _alert_settings())
            self.assertEqual(post.call_count, 0)
            post.return_value = SimpleNamespace(status_code=200)
            alert_service.notify_batch(_batch(), "batch.completed", _alert_settings(ALERT_WEBHOOK_URL="http://hook.test/x"))
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.args[0], "http://hook.test/x")
            self.assertEqual(post.call_args.kwargs["json"]["event"], "batch.completed")

    def test_telegram_and_email_when_configured(self):
        from application.services import alert_service

        settings = _alert_settings(
            ALERT_WEBHOOK_URL="http://hook.test/x",
            ALERT_TELEGRAM_BOT_TOKEN="tok",
            ALERT_TELEGRAM_CHAT_ID="42",
            ALERT_EMAIL_RESEND_KEY="rk",
            ALERT_EMAIL_FROM="alerts@example.test",
            ALERT_EMAIL_TO="a@example.test, b@example.test",
        )
        with mock.patch.object(alert_service.requests, "post") as post:
            post.return_value = SimpleNamespace(status_code=200)
            alert_service.notify_batch(_batch(), "batch.completed", settings)
            urls = [call.args[0] for call in post.call_args_list]
            self.assertEqual(post.call_count, 3)
            self.assertTrue(any("api.telegram.org/bottok/sendMessage" in url for url in urls))
            self.assertTrue(any("api.resend.com/emails" in url for url in urls))
            email_call = [call for call in post.call_args_list if "resend" in call.args[0]][0]
            self.assertEqual(email_call.kwargs["json"]["to"], ["a@example.test", "b@example.test"])

    def test_delivery_failures_are_swallowed(self):
        from application.services import alert_service

        settings = _alert_settings(ALERT_WEBHOOK_URL="http://hook.test/x", ALERT_TELEGRAM_BOT_TOKEN="t", ALERT_TELEGRAM_CHAT_ID="1")
        with mock.patch.object(alert_service.requests, "post", side_effect=RuntimeError("boom")):
            alert_service.notify_batch(_batch(), "batch.completed", settings)
            alert_service.notify_watchlist({"name": "w"}, [{"url": ONION_A, "kind": "changed", "detail": "x"}], settings)


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class ScheduleHelperTests(unittest.TestCase):
    def test_next_run_time(self):
        now = datetime(2026, 1, 2, 3, 4, 5)
        self.assertEqual(next_run_time(now, 30), datetime(2026, 1, 2, 3, 34, 5))
        self.assertEqual(next_run_time(now, 0), datetime(2026, 1, 2, 3, 5, 5))

    def test_canonical_seed_targets(self):
        targets = canonical_seed_targets(
            "http://" + "a" * 56 + ".onion:80/x utm\n" + ONION_A + "\nhttp://example.com/\nhttp://" + "c" * 16 + ".onion/\nnot-an-url"
        )
        self.assertEqual([info.url for info in targets], [ONION_A])
        self.assertEqual(targets[0].onion_host, HOST_A)


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class WatchTests(unittest.TestCase):
    def test_is_alive(self):
        self.assertTrue(is_alive(200))
        self.assertTrue(is_alive("204"))
        self.assertFalse(is_alive(503))
        self.assertFalse(is_alive(301))
        self.assertFalse(is_alive(None))

    def test_build_watch_policy_budgets(self):
        targets = canonical_seed_targets("\n".join([ONION_A, ONION_B, ONION_A.replace("/x", "/z")]))
        policy = build_watch_policy(targets)
        self.assertEqual(policy.target_depth, 0)
        self.assertEqual(policy.screenshot_policy, "off")
        self.assertEqual(policy.recrawl_after_days, 0)
        self.assertEqual(len(targets), 3)
        self.assertEqual(policy.max_pages_per_batch, 3)
        self.assertGreaterEqual(policy.max_pages_per_host, 10)
        self.assertEqual(policy.validate(), [])

    def test_classify_change(self):
        base = {"status": 200, "title": "Home", "content_hash": "aaa", "body_len": 100, "links_count": 5}
        self.assertIsNone(classify_change(None, base))
        self.assertIsNone(classify_change(base, dict(base)))
        appeared = classify_change({"status": 503, "title": "", "content_hash": "", "body_len": 0, "links_count": 0}, base)
        self.assertEqual(appeared["kind"], "appeared")
        disappeared = classify_change(base, {"status": 503, "title": "", "content_hash": "", "body_len": 0, "links_count": 0})
        self.assertEqual(disappeared["kind"], "disappeared")
        changed = classify_change(base, {"status": 200, "title": "Home", "content_hash": "bbb", "body_len": 140, "links_count": 7})
        self.assertEqual(changed["kind"], "changed")
        self.assertFalse(changed["title_changed"])
        self.assertTrue(changed["content_changed"])
        self.assertIn("+40 chars", changed["detail"])
        self.assertIn("links 5 → 7", changed["detail"])
        title_only = classify_change(base, {"status": 200, "title": "News", "content_hash": "aaa", "body_len": 100, "links_count": 5})
        self.assertEqual(title_only["kind"], "changed")
        self.assertTrue(title_only["title_changed"])
        self.assertFalse(title_only["content_changed"])
        self.assertIsNone(classify_change({"status": 503, "title": "", "content_hash": "", "body_len": 0, "links_count": 0}, {"status": 503, "title": "", "content_hash": "", "body_len": 0, "links_count": 0}))


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class ExportTests(unittest.TestCase):
    def test_batch_fields_match_columns(self):
        fields = batch_export_fields({"label": "x", "labels": ["a", "b"], "stats": {"pages_done": 2}, "_id": ObjectId()})
        self.assertEqual(list(fields.keys()), BATCH_EXPORT_COLUMNS)
        self.assertEqual(fields["labels"], "a;b")
        self.assertEqual(fields["pages_done"], 2)

    def test_job_fields_match_columns(self):
        job = {"url": ONION_A, "depth": 1, "kind": "link", "status": "succeeded", "_id": ObjectId(), "document_id": ObjectId()}
        fields = job_export_fields(job)
        self.assertEqual(list(fields.keys()), JOB_EXPORT_COLUMNS)
        self.assertEqual(fields["url"], ONION_A)
        self.assertEqual(fields["document_id"], str(job["document_id"]))

    def test_csv_line_escapes(self):
        line = csv_line(["a,b", 'say "hi"', None])
        self.assertEqual(line, '"a,b","say ""hi""",\n')


if __name__ == "__main__":
    unittest.main()
