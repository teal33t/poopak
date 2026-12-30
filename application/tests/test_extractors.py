"""Tests for the lxml HTML extractor."""

import unittest

from application.crawler.html_extractors import Extractor

ONION_A = "http://" + "a" * 56 + ".onion"
ONION_B = "b" * 56 + ".onion"
ONION_C = "c" * 56 + ".onion"


class ExtractorTests(unittest.TestCase):
    def test_relative_links_resolved_against_page_url(self):
        extractor = Extractor(base_url=ONION_A + "/dir/page", html='<a href="next.html">Next</a>')
        links = extractor.get_links()
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["url"], ONION_A + "/dir/next.html")
        self.assertTrue(links[0]["is_onion"])
        self.assertTrue(links[0]["in_scope"])
        self.assertEqual(links[0]["anchor"], "Next")

    def test_root_relative_and_base_href(self):
        html = '<base href="/sub/"><a href="/root">R</a><a href="rel">x</a>'
        links = Extractor(base_url=ONION_A + "/dir/page", html=html).get_links()
        urls = [link["url"] for link in links]
        self.assertEqual(urls, [ONION_A + "/root", ONION_A + "/sub/rel"])

    def test_schemes_skipped_and_cross_host_links(self):
        html = (
            '<a href="mailto:a@b.com">m</a>'
            '<a href="javascript:void(0)">j</a>'
            f'<a href="http://{ONION_B}/x?a=1#frag">other</a>'
            '<a href="http://example.com/">clear</a>'
        )
        links = Extractor(base_url=ONION_A + "/", html=html).get_links()
        by_url = {link["url"]: link for link in links}
        self.assertEqual(len(links), 2)
        self.assertIn(f"http://{ONION_B}/x?a=1#frag", by_url)
        self.assertFalse(by_url[f"http://{ONION_B}/x?a=1#frag"]["in_scope"])
        self.assertTrue(by_url[f"http://{ONION_B}/x?a=1#frag"]["is_onion"])
        self.assertIn("http://example.com/", by_url)
        self.assertFalse(by_url["http://example.com/"]["is_onion"])

    def test_links_deduplicated_within_page(self):
        html = f'<a href="/a">one</a><a href="/a">two</a>'
        self.assertEqual(len(Extractor(base_url=ONION_A + "/", html=html).get_links()), 1)

    def test_meta_refresh_target_included(self):
        html = f'<html><head><meta http-equiv="refresh" content="0; url=/next"></head><body>x</body></html>'
        links = Extractor(base_url=ONION_A + "/", html=html).get_links()
        self.assertEqual(links[-1]["url"], ONION_A + "/next")
        self.assertEqual(links[-1]["anchor"], "[meta refresh]")

    def test_title_and_body_skip_scripts(self):
        html = (
            "<html><head><title>  Hello &amp; bye </title></head>"
            "<body><script>var secret = 1;</script><style>.a{}</style>"
            "<p>one</p><p>two <b>bold</b></p></body></html>"
        )
        extractor = Extractor(base_url=ONION_A + "/", html=html)
        self.assertEqual(extractor.get_title(), "Hello & bye")
        body = extractor.get_body()
        self.assertNotIn("secret", body)
        self.assertIn("one", body)
        self.assertIn("two bold", body)

    def test_emails_from_text_and_mailto(self):
        html = '<p>write to Info@Example.COM or <a href="mailto:other@example.org?subject=x">mail</a></p>'
        emails = Extractor(base_url=ONION_A + "/", html=html).get_emails()
        self.assertEqual(emails, ["info@example.com", "other@example.org"])

    def test_onion_mentions_from_text_and_links(self):
        html = f"<p>Visit {ONION_B} today. Also {ONION_C}.</p>"
        hosts = Extractor(base_url=ONION_A + "/", html=html).get_onion_hosts()
        self.assertEqual(hosts, [ONION_B, ONION_C])

    def test_empty_html_is_safe(self):
        extractor = Extractor(base_url=ONION_A + "/", html="")
        self.assertEqual(extractor.get_links(), [])
        self.assertIsNone(extractor.get_title())
        self.assertFalse(extractor.get_body())
        self.assertEqual(extractor.get_emails(), [])

    def test_addresses_extracted(self):
        btc = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"
        eth = "0x52908400098527886E0F7030069857D2E4169EE7"
        xmr = "4" + "0" + "B" * 93
        html = f"<p>{btc} {eth} {xmr}</p>"
        addresses = Extractor(base_url=ONION_A + "/", html=html).get_addresses()
        self.assertIn(btc, addresses["btc"])
        self.assertIn(eth.lower(), [address.lower() for address in addresses["eth"]])
        self.assertIn(xmr, addresses["monero"])

    def test_nano_addresses_extracted(self):
        nano = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"
        other = "nano_11131a3ia3a81w61k4id3i8iw5ri46b3871o4rdji8at5eg3t9izij86w3hz"
        html = (
            f"<p>Donate: {nano}.</p><p>Old form xrb_{nano[5:]}</p>"
            f"<div>{other}</div>"
            f"<p>Too short nano_{nano[5:-1]} and wrong first character nano_2{nano[6:]}</p>"
            f"<p>Not standalone x{other} {other}9</p>"
        )
        addresses = Extractor(base_url=ONION_A + "/", html=html).get_addresses()
        self.assertEqual(addresses["nano"], [nano, other])

    def test_xml_declaration_tolerated(self):
        html = '<?xml version="1.0" encoding="utf-8"?><html><body><a href="/x">x</a></body></html>'
        links = Extractor(base_url=ONION_A + "/", html=html).get_links()
        self.assertEqual(links[0]["url"], ONION_A + "/x")

    def test_fragment_only_links_skipped(self):
        html = '<a href="#top">top</a><a href="/a#frag">a</a>'
        links = Extractor(base_url=ONION_A + "/", html=html).get_links()
        self.assertEqual([link["url"] for link in links], [ONION_A + "/a#frag"])


if __name__ == "__main__":
    unittest.main()
