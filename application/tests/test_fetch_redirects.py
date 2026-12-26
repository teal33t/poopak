"""Tests for the redirect-guarding fetcher, with the transport faked out."""

import unittest
from unittest import mock

from application.crawler.url_policy import CrawlPolicy, redirect_guard

try:
    import pycurl

    from application.crawler import curl as curl_module
    from application.crawler.curl import fetch

    HAVE_PYCURL = True
except Exception:  # pycurl is only installed in the container image
    curl_module = None
    HAVE_PYCURL = False

ONION_A = "http://" + "a" * 56 + ".onion"
ONION_B = "http://" + "b" * 56 + ".onion"


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None, location=None, truncated=False):
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.location = location if location is not None else self.headers.get("location")
        self.truncated = truncated


def ok(body=b"<html><body>hi</body></html>"):
    return FakeResponse(200, body, {"content-type": "text/html; charset=utf-8"})


@unittest.skipUnless(HAVE_PYCURL, "pycurl transport is not available")
class FetchTests(unittest.TestCase):
    def setUp(self):
        sleeper = mock.patch.object(curl_module.time, "sleep", lambda *_args, **_kwargs: None)
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def run_fetch(self, responses, url=ONION_A + "/", **kwargs):
        calls = []

        def fake_request(target, timeout, max_bytes):
            calls.append(target)
            item = responses[target]
            if isinstance(item, list):
                item = item.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch.object(curl_module, "_request", side_effect=fake_request):
            result = fetch(url, **kwargs)
        return result, calls

    def test_ok_decodes_header_charset(self):
        url = ONION_A + "/"
        result, calls = self.run_fetch(
            {url: FakeResponse(200, "caf\u00e9".encode("latin-1"), {"content-type": "text/html; charset=iso-8859-1"})}
        )
        self.assertEqual(result.status, 200)
        self.assertEqual(result.html, "caf\u00e9")
        self.assertEqual(result.final_url, url)
        self.assertEqual(result.redirect_chain, [])
        self.assertEqual(calls, [url])

    def test_meta_charset_sniffed_from_body(self):
        url = ONION_A + "/"
        body = b'<html><head><meta charset="windows-1256"></head><body>' + "\u0633\u0644\u0627\u0645".encode("windows-1256") + b"</body></html>"
        result, _ = self.run_fetch({url: FakeResponse(200, body, {"content-type": "text/html"})})
        self.assertIn("\u0633\u0644\u0627\u0645", result.html)

    def test_onion_to_onion_redirect_followed(self):
        responses = {
            ONION_A + "/": FakeResponse(302, b"", {"location": ONION_B + "/home"}),
            ONION_B + "/home": ok(b"<p>landing</p>"),
        }
        result, calls = self.run_fetch(responses)
        self.assertEqual(calls, [ONION_A + "/", ONION_B + "/home"])
        self.assertEqual(result.status, 200)
        self.assertEqual(result.final_url, ONION_B + "/home")
        self.assertEqual(result.redirect_error, None)
        self.assertEqual(result.redirect_chain, [{"url": ONION_A + "/", "status": 302, "location": ONION_B + "/home"}])
        self.assertEqual(result.html, "<p>landing</p>")

    def test_relative_redirect_resolved_against_current_url(self):
        responses = {
            ONION_A + "/": FakeResponse(301, b"", {"location": "/next"}),
            ONION_A + "/next": ok(),
        }
        result, calls = self.run_fetch(responses)
        self.assertEqual(result.final_url, ONION_A + "/next")
        self.assertEqual(result.redirect_chain[0]["location"], ONION_A + "/next")
        self.assertEqual(len(calls), 2)

    def test_clearnet_redirect_blocked_without_requesting_it(self):
        responses = {ONION_A + "/": FakeResponse(302, b"", {"location": "http://example.com/"})}
        result, calls = self.run_fetch(responses)
        self.assertEqual(calls, [ONION_A + "/"])
        self.assertEqual(result.status, 302)
        self.assertEqual(result.redirect_error, "redirect_clearnet")
        self.assertEqual(result.final_url, ONION_A + "/")
        self.assertEqual(result.html, None)
        self.assertEqual(result.redirect_chain[-1]["location"], "http://example.com/")

    def test_cross_host_redirect_blocked_by_policy_guard(self):
        responses = {
            ONION_A + "/": FakeResponse(302, b"", {"location": ONION_B + "/x"}),
        }
        guard = redirect_guard(CrawlPolicy(follow_cross_onion=False), ONION_A + "/")
        result, calls = self.run_fetch(responses, allow_redirect=guard)
        self.assertEqual(result.redirect_error, "redirect_cross_host")
        self.assertEqual(calls, [ONION_A + "/"])

    def test_redirect_loop_detected(self):
        responses = {
            ONION_A + "/": FakeResponse(302, b"", {"location": ONION_B + "/"}),
            ONION_B + "/": FakeResponse(302, b"", {"location": ONION_A + "/"}),
        }
        result, calls = self.run_fetch(responses)
        self.assertEqual(result.redirect_error, "redirect_loop")
        self.assertEqual(calls, [ONION_A + "/", ONION_B + "/"])
        self.assertEqual(len(result.redirect_chain), 2)

    def test_too_many_redirects_stopped_at_budget(self):
        hosts = ["http://" + char * 56 + ".onion/" for char in "abcdefg"]
        responses = {
            hosts[index]: FakeResponse(302, b"", {"location": hosts[index + 1]}) for index in range(6)
        }
        result, calls = self.run_fetch(responses, redirect_hops=5)
        self.assertEqual(result.redirect_error, "too_many_redirects")
        self.assertEqual(calls, hosts[:6])

    def test_transport_error_retried_then_succeeds(self):
        url = ONION_A + "/"
        result, _ = self.run_fetch({url: [pycurl.error(7, "connect failed"), ok()]}, attempts=2)
        self.assertEqual(result.status, 200)
        self.assertEqual(result.attempts, 2)
        self.assertIsNone(result.error)

    def test_transport_error_exhausted_yields_503(self):
        url = ONION_A + "/"
        result, calls = self.run_fetch({url: [pycurl.error(7, "connect failed"), pycurl.error(7, "again")]}, attempts=2)
        self.assertEqual(result.status, 503)
        self.assertEqual(result.attempts, 2)
        self.assertIn("curl 7", result.error)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(result.html)

    def test_redirect_without_location_is_not_followed(self):
        url = ONION_A + "/"
        result, calls = self.run_fetch({url: FakeResponse(302)}, )
        self.assertEqual(calls, [url])
        self.assertEqual(result.status, 302)
        self.assertEqual(result.redirect_error, None)
        self.assertEqual(result.redirect_chain, [])

    def test_real_request_body_runs_and_reports_transport_error(self):
        # Executes the real _request function (not the fake) against an
        # unreachable Tor proxy. A NameError in that function would surface
        # here instead of during a live crawl.
        with self.assertRaises(pycurl.error):
            curl_module._request(ONION_A + "/", timeout=1, max_bytes=1024)


if __name__ == "__main__":
    unittest.main()
