"""Tests for batch engine logic that does not need a database."""

import unittest
from datetime import datetime, timedelta

from application.crawler.url_policy import CrawlPolicy

try:
    from bson import ObjectId

    from application.crawler import batch_runner
    from application.crawler.curl import FetchResult
    from application.services.job_service import jsonable, progress_from_counts

    HAVE_BACKEND_DEPS = True
except Exception:  # pymongo / pycurl are only installed in the container image
    HAVE_BACKEND_DEPS = False

ONION_A = "http://" + "a" * 56 + ".onion"
ONION_B = "http://" + "b" * 56 + ".onion"
ONION_C = "http://" + "c" * 56 + ".onion"
HOST_B = "b" * 56 + ".onion"
HOST_C = "c" * 56 + ".onion"


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class ExtractPageTests(unittest.TestCase):
    def test_html_page_fields(self):
        html = f'<html><head><title>T</title></head><body><a href="/x">X</a><p>mail a@b.co {ONION_B}</p></body></html>'
        result = FetchResult(url=ONION_A + "/", final_url=ONION_A + "/", status=200, html=html)
        page = batch_runner.extract_page(result, CrawlPolicy())
        self.assertEqual(page["title"], "T")
        self.assertIn("mail", page["body"])
        self.assertEqual(page["links"][0]["url"], ONION_A + "/x")
        self.assertIn(HOST_B, page["onion_hosts"])
        self.assertIn("a@b.co", page["emails"])
        self.assertTrue(page["content_hash"])
        self.assertEqual(page["html"], html)

    def test_text_plain_response_has_body_and_mentions(self):
        body = b"Directory list: " + ONION_B.encode() + b" and " + ONION_C.encode()
        result = FetchResult(
            url=ONION_A + "/list.txt",
            final_url=ONION_A + "/list.txt",
            status=200,
            html=body.decode(),
            headers={"content-type": "text/plain"},
        )
        page = batch_runner.extract_page(result, CrawlPolicy())
        self.assertIsNone(page["html"])
        self.assertEqual(page["links"], [])
        self.assertEqual(sorted(page["onion_hosts"]), sorted([HOST_B, HOST_C]))

    def test_empty_result_returns_none(self):
        result = FetchResult(url=ONION_A + "/", final_url=ONION_A + "/", status=404)
        self.assertIsNone(batch_runner.extract_page(result, CrawlPolicy()))


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class FreshnessTests(unittest.TestCase):
    def test_fresh_live_page_skipped_within_window(self):
        doc = {"status": 200, "seen_time": datetime.utcnow() - timedelta(days=3)}
        self.assertTrue(batch_runner._is_fresh(doc, CrawlPolicy(recrawl_after_days=30)))

    def test_old_page_recrawled(self):
        doc = {"status": 200, "seen_time": datetime.utcnow() - timedelta(days=31)}
        self.assertFalse(batch_runner._is_fresh(doc, CrawlPolicy(recrawl_after_days=30)))

    def test_error_document_recrawled(self):
        doc = {"status": 503, "seen_time": datetime.utcnow()}
        self.assertFalse(batch_runner._is_fresh(doc, CrawlPolicy()))

    def test_redirect_stub_counts_as_fresh(self):
        doc = {"status": 302, "seen_time": datetime.utcnow()}
        self.assertTrue(batch_runner._is_fresh(doc, CrawlPolicy()))

    def test_zero_recrawl_days_always_refetches(self):
        doc = {"status": 200, "seen_time": datetime.utcnow()}
        self.assertFalse(batch_runner._is_fresh(doc, CrawlPolicy(recrawl_after_days=0)))

    def test_missing_timestamp_not_fresh(self):
        self.assertFalse(batch_runner._is_fresh({"status": 200}, CrawlPolicy()))
        self.assertFalse(batch_runner._is_fresh({"status": 200, "seen_time": "not a date"}, CrawlPolicy()))

    def test_last_crawled_at_preferred(self):
        doc = {"status": 200, "seen_time": datetime.utcnow() - timedelta(days=90), "last_crawled_at": datetime.utcnow()}
        self.assertTrue(batch_runner._is_fresh(doc, CrawlPolicy(recrawl_after_days=30)))


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class SnapshotHelpersTests(unittest.TestCase):
    def test_progress_from_counts(self):
        progress = progress_from_counts({"succeeded": 6, "failed": 2, "queued": 10, "running": 2, "skipped": 0})
        self.assertEqual(progress["total"], 20)
        self.assertEqual(progress["finished"], 8)
        self.assertEqual(progress["percent"], 40.0)

    def test_progress_empty(self):
        progress = progress_from_counts({})
        self.assertEqual(progress["percent"], 0.0)
        self.assertEqual(progress["total"], 0)

    def test_jsonable(self):
        oid = ObjectId()
        value = jsonable({"id": oid, "when": datetime(2026, 1, 2, 3, 4, 5), "nested": [{"a": 1}]})
        self.assertEqual(value["id"], str(oid))
        self.assertEqual(value["when"], "2026-01-02T03:04:05Z")
        self.assertEqual(value["nested"], [{"a": 1}])


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class LabelTests(unittest.TestCase):
    def test_normalize_labels(self):
        from application.services.seed_service import normalize_labels

        self.assertEqual(normalize_labels("News,  directory ,,news"), ["news", "directory"])
        self.assertEqual(normalize_labels(None), [])
        self.assertEqual(normalize_labels(["A B", " c "]), ["a-b", "c"])


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class LogHandlerTests(unittest.TestCase):
    def test_redis_log_handler_formats_lines(self):
        import logging

        from application.crawler.batch_events import RedisLogHandler

        collected = []

        class FakeEvents:
            def append_log(self, batch_id, line):
                collected.append((batch_id, line))

        handler = RedisLogHandler(FakeEvents(), "batch-1")
        record = logging.LogRecord("application.crawler.batch_runner", logging.INFO, __file__, 1, "hello %s", ("world",), None)
        handler.emit(record)
        self.assertEqual(len(collected), 1)
        self.assertEqual(collected[0][0], "batch-1")
        self.assertIn("INFO hello world", collected[0][1])
        self.assertRegex(collected[0][1], r"^\d\d:\d\d:\d\d ")

        # Library request chatter is kept out of the 200-line batch log tail.
        noise = logging.LogRecord("elastic_transport.transport", logging.INFO, __file__, 1, "POST /_update", (), None)
        handler.emit(noise)
        self.assertEqual(len(collected), 1)


@unittest.skipUnless(HAVE_BACKEND_DEPS, "backend dependencies are not available")
class RequeueOverrideTests(unittest.TestCase):
    def test_none_resets_depth_to_unlimited(self):
        from application.services.seed_service import merge_policy_overrides

        merged = merge_policy_overrides(
            {"target_depth": 0, "max_pages_per_host": 6, "max_pages_per_batch": 25},
            {"target_depth": None, "max_pages_per_host": 10, "max_pages_per_batch": ""},
        )
        self.assertIsNone(merged["target_depth"])
        self.assertEqual(merged["max_pages_per_host"], 10)
        self.assertEqual(merged["max_pages_per_batch"], 25)

    def test_finite_depth_and_unknown_keys(self):
        from application.services.seed_service import merge_policy_overrides

        merged = merge_policy_overrides({"target_depth": None, "max_pages_per_host": 300}, {"target_depth": 2, "nope": 1})
        self.assertEqual(merged["target_depth"], 2)
        self.assertNotIn("nope", merged)
        self.assertEqual(merged["max_pages_per_host"], 300)

    def test_batch_page_budget_zero_means_unlimited(self):
        from application.crawler.url_policy import CrawlPolicy, policy_from_preset

        self.assertEqual(CrawlPolicy().max_pages_per_batch, 0)
        self.assertEqual(CrawlPolicy().validate(), [])
        self.assertEqual(policy_from_preset("max_coverage").max_pages_per_batch, 0)
        explicit = CrawlPolicy.from_dict({"max_pages_per_batch": 50000})
        self.assertEqual(explicit.max_pages_per_batch, 50000)
        self.assertEqual(explicit.validate(), [])


if __name__ == "__main__":
    unittest.main()
