"""Tests for URL classification, canonicalization and crawl policy rules."""

import unittest

from application.crawler.url_policy import (
    CrawlPolicy,
    UrlKind,
    canonicalize_url,
    classify_url,
    evaluate_url,
    extract_onion_hosts,
    is_binary_url,
    policy_from_preset,
    redirect_guard,
    split_seed_text,
)

ONION_A = "a" * 56 + ".onion"
ONION_B = "b" * 56 + ".onion"
ONION_C = "c" * 56 + ".onion"


class ClassifyTests(unittest.TestCase):
    def test_valid_v3_onion(self):
        info = classify_url(f"http://{ONION_A}/path?x=1")
        self.assertEqual(info.kind, UrlKind.ONION)
        self.assertEqual(info.onion_host, ONION_A)
        self.assertEqual(info.url, f"http://{ONION_A}/path?x=1")

    def test_bare_hostname_gets_scheme(self):
        info = classify_url(ONION_A)
        self.assertEqual(info.kind, UrlKind.ONION)
        self.assertEqual(info.url, f"http://{ONION_A}")

    def test_uppercase_and_https_onion_normalized(self):
        info = classify_url(f"HTTPS://{ONION_A.upper()}:443/")
        self.assertEqual(info.kind, UrlKind.ONION)
        self.assertEqual(info.url, f"http://{ONION_A}/")

    def test_legacy_v2_detected_but_not_crawlable(self):
        info = classify_url("http://" + "d" * 16 + ".onion")
        self.assertEqual(info.kind, UrlKind.ONION_V2)
        decision = evaluate_url("http://" + "d" * 16 + ".onion", CrawlPolicy())
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "legacy_v2")

    def test_malformed_onion(self):
        info = classify_url("http://" + "1" * 56 + ".onion")  # 1 is not base32
        self.assertEqual(info.kind, UrlKind.INVALID)

    def test_clearnet_and_schemes(self):
        self.assertEqual(classify_url("http://example.com/x").kind, UrlKind.CLEARNET)
        self.assertEqual(classify_url("mailto:user@example.com").kind, UrlKind.INVALID)
        self.assertEqual(classify_url("javascript:alert(1)").kind, UrlKind.INVALID)
        self.assertEqual(classify_url("").kind, UrlKind.INVALID)

    def test_canonicalize_strips_tracking_and_fragment(self):
        self.assertEqual(
            canonicalize_url(f"http://{ONION_A}/p?utm_source=x&id=2#frag"),
            f"http://{ONION_A}/p?id=2",
        )
        self.assertEqual(
            canonicalize_url(f"http://{ONION_A}/p?id=2&utm_medium=y"),
            f"http://{ONION_A}/p?id=2",
        )

    def test_canonicalize_normalizes_dot_segments(self):
        self.assertEqual(canonicalize_url(f"http://{ONION_A}/a/./b/../c"), f"http://{ONION_A}/a/c")

    def test_canonicalize_removes_credentials_and_default_port(self):
        self.assertEqual(canonicalize_url("http://user:pw@example.com:80/x#f"), "http://example.com/x")
        self.assertEqual(canonicalize_url("http://example.com:8080/x"), "http://example.com:8080/x")

    def test_canonicalize_quotes_non_ascii_path(self):
        url = canonicalize_url(f"http://{ONION_A}/caf\u00e9")
        self.assertIn("%C3%A9", url)


class EvaluateTests(unittest.TestCase):
    def test_clearnet_blocked_by_default_and_allowed_when_opted_in(self):
        policy = CrawlPolicy()
        decision = evaluate_url("http://example.com/", policy)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "clearnet")
        self.assertTrue(evaluate_url("http://example.com/", CrawlPolicy(follow_clearnet=True)).allowed)

    def test_binary_extension_skipped(self):
        self.assertTrue(is_binary_url(f"http://{ONION_A}/site.zip"))
        self.assertTrue(is_binary_url(f"http://{ONION_A}/IMAGE.JPG"))
        self.assertFalse(is_binary_url(f"http://{ONION_A}/sitemap.xml"))
        self.assertFalse(is_binary_url(f"http://{ONION_A}/readme.txt"))
        decision = evaluate_url(f"http://{ONION_A}/site.zip", CrawlPolicy())
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "binary")

    def test_include_exclude_regex(self):
        policy = CrawlPolicy(include_regex=r"/forum/", exclude_regex=r"/logout$")
        self.assertTrue(evaluate_url(f"http://{ONION_A}/forum/1", policy).allowed)
        self.assertEqual(evaluate_url(f"http://{ONION_A}/news/1", policy).reason, "not_included")
        self.assertEqual(evaluate_url(f"http://{ONION_A}/forum/logout", policy).reason, "excluded_by_rule")


class RedirectGuardTests(unittest.TestCase):
    def test_onion_to_onion_allowed(self):
        guard = redirect_guard(CrawlPolicy(), f"http://{ONION_A}/")
        self.assertEqual(guard(f"http://{ONION_B}/x"), (True, ""))

    def test_cross_host_blocked_when_disabled(self):
        guard = redirect_guard(CrawlPolicy(follow_cross_onion=False), f"http://{ONION_A}/")
        self.assertEqual(guard(f"http://{ONION_B}/x")[1], "redirect_cross_host")
        self.assertTrue(guard(f"http://{ONION_A}/other")[0])

    def test_clearnet_redirect_blocked(self):
        guard = redirect_guard(CrawlPolicy(), f"http://{ONION_A}/")
        self.assertEqual(guard("http://example.com/")[1], "redirect_clearnet")

    def test_legacy_and_invalid_targets_blocked(self):
        guard = redirect_guard(CrawlPolicy(), f"http://{ONION_A}/")
        self.assertEqual(guard("http://" + "e" * 16 + ".onion/")[1], "redirect_legacy_target")
        self.assertEqual(guard("mailto:x@y")[1], "redirect_invalid_target")


class PolicyTests(unittest.TestCase):
    def test_defaults_are_coverage_policy(self):
        policy = CrawlPolicy()
        self.assertIsNone(policy.target_depth)
        self.assertFalse(policy.follow_clearnet)
        self.assertTrue(policy.follow_cross_onion)
        self.assertTrue(policy.record_clearnet)
        self.assertEqual(policy.validate(), [])

    def test_from_dict_ignores_unknown_and_coerces(self):
        policy = CrawlPolicy.from_dict(
            {"target_depth": "unlimited", "concurrency_total": "16", "follow_clearnet": "false", "bogus": 1}
        )
        self.assertIsNone(policy.target_depth)
        self.assertEqual(policy.concurrency_total, 16)
        self.assertFalse(policy.follow_clearnet)

    def test_validate_rejects_bad_values(self):
        self.assertTrue(CrawlPolicy(concurrency_total=0).validate())
        self.assertTrue(CrawlPolicy(concurrency_total=2, concurrency_per_host=4).validate())
        self.assertTrue(CrawlPolicy(target_depth=99).validate())
        self.assertTrue(CrawlPolicy(include_regex="(").validate())
        self.assertTrue(CrawlPolicy(screenshot_policy="sometimes").validate())

    def test_presets(self):
        self.assertEqual(policy_from_preset("single_page").target_depth, 0)
        self.assertEqual(policy_from_preset("max_coverage").max_pages_per_host, 600)
        self.assertEqual(policy_from_preset("unknown"), CrawlPolicy())


class SeedParsingTests(unittest.TestCase):
    def test_split_seed_text(self):
        text = f'http://{ONION_A}/x, {ONION_B}\n"{ONION_C}:80/y" example.com'
        self.assertEqual(
            split_seed_text(text),
            [f"http://{ONION_A}/x", ONION_B, f"{ONION_C}:80/y", "example.com"],
        )

    def test_extract_onion_hosts_dedupes_and_lowercases(self):
        text = f"see {ONION_A.upper()} and {ONION_B}. also {ONION_A}."
        self.assertEqual(extract_onion_hosts(text), [ONION_A, ONION_B])

    def test_truncated_onion_not_mentioned(self):
        self.assertEqual(extract_onion_hosts("http://" + "a" * 55 + ".onion"), [])


if __name__ == "__main__":
    unittest.main()
