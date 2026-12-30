"""Unit tests for Phase 3: enrichment, JS render policy, archives, Tor stats, MCP."""

import json
import socket
import threading
import unittest
from unittest import mock

from application.config import Settings
from application.crawler.archive_service import archive_files, enqueue_archive
from application.crawler.browser_render import (
    RenderResult,
    RenderUnavailable,
    _is_allowed_request,
    build_splash_url,
    needs_js_render,
    parse_splash_result,
    render_page,
    should_render_page,
)
from application.crawler.url_policy import CrawlPolicy, JS_RENDER_MODES, policy_from_preset
from application.mcp.server import handle_rpc
from application.mcp.tools import call_tool, resource_templates, tool_schemas
from application.services.enrichment_service import EnrichmentService, enrichment_from_fields
from application.services.tor_stats_service import (
    TorControlClient,
    TorControlError,
    TorStatsService,
    parse_stats,
)

ONION = "a" * 56 + ".onion"
ONION_B = "b" * 56 + ".onion"


class EnrichmentTests(unittest.TestCase):
    def test_extracts_contacts_wallets_social_and_mentions(self):
        body = (
            "Contact ops@example.org or @poopak_ops on Telegram. Matrix @admin:example.org. "
            f"Mention http://{ONION_B}/ and key fingerprint: "
            "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
        )
        links = [
            {"url": "https://twitter.com/poopak_team"},
            {"url": "https://t.me/poopak_news"},
            {"url": "https://github.com/example-user"},
            {"url": "https://example.com/not-social"},
        ]
        addresses = {
            "btc": ["1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"],
            "eth": ["0x" + "a" * 40],
            "monero": ["4" + "A" * 94],
            "nano": ["nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"],
        }
        pgp = ["-----BEGIN PGP PUBLIC KEY BLOCK-----\nABCDEF0123456789ABCDEF0123456789ABCDEF01\n-----END-----"]
        enrichment = enrichment_from_fields(["Ops@Example.org", "not-an-email"], addresses, pgp, links, body)
        self.assertEqual(enrichment["version"], 1)
        self.assertEqual(enrichment["emails"], ["ops@example.org"])
        self.assertEqual(enrichment["wallets"]["btc"], addresses["btc"])
        self.assertEqual(enrichment["wallets"]["eth"], addresses["eth"])
        self.assertEqual(enrichment["wallets"]["nano"], addresses["nano"])
        social = {(item["platform"], item["handle"]) for item in enrichment["social"]}
        self.assertIn(("twitter", "poopak_team"), social)
        self.assertIn(("telegram", "poopak_news"), social)
        self.assertIn(("github", "example-user"), social)
        self.assertIn("poopak_news", enrichment["telegram"])
        self.assertIn("@admin:example.org", enrichment["matrix"])
        self.assertEqual(enrichment["pgp"]["count"], 1)
        self.assertIn("ABCDEF0123456789ABCDEF0123456789ABCDEF01", enrichment["pgp"]["fingerprints"])
        self.assertIn(ONION_B, enrichment["onion_mentions"])

    def test_empty_fields_are_safe(self):
        enrichment = enrichment_from_fields()
        self.assertEqual(enrichment["emails"], [])
        self.assertEqual(enrichment["social"], [])
        self.assertEqual(enrichment["onion_mentions"], [])


class JsRenderPolicyTests(unittest.TestCase):
    def test_policy_default_and_validation(self):
        policy = CrawlPolicy()
        self.assertEqual(policy.js_render, "auto")
        self.assertEqual(policy.validate(), [])
        self.assertEqual(CrawlPolicy.from_dict({"js_render": "always"}).js_render, "always")
        bad = CrawlPolicy.from_dict({"js_render": "sometimes"})
        self.assertTrue(any("js_render" in err for err in bad.validate()))
        self.assertEqual(JS_RENDER_MODES, ("auto", "always", "off"))
        self.assertEqual(policy_from_preset("single_page").js_render, "auto")

    def test_needs_js_render_heuristics(self):
        self.assertTrue(needs_js_render('<html><body><div id="root"></div><script src="app.js"></script></body></html>', ""))
        self.assertTrue(needs_js_render("<html><body><p>Please enable JavaScript to view this site.</p></body></html>", "Please enable JavaScript to view this site."))
        self.assertTrue(needs_js_render("<html><body><noscript>Enable JS</noscript></body></html>", ""))
        long_body = "word " * 300
        self.assertFalse(needs_js_render("<html><body><p>" + long_body + "</p></body></html>", long_body))
        self.assertFalse(needs_js_render("", ""))

    def test_should_render_page_modes(self):
        js_html = '<html><body><div id="app"></div><script src="x.js"></script></body></html>'
        static_html = "<html><body><p>" + ("text " * 200) + "</p></body></html>"
        self.assertTrue(should_render_page("always", static_html, "text"))
        self.assertFalse(should_render_page("off", js_html, ""))
        self.assertTrue(should_render_page("auto", js_html, ""))
        self.assertFalse(should_render_page("auto", static_html, "text " * 200))

    def test_clearnet_requests_blocked_in_renderer(self):
        self.assertTrue(_is_allowed_request(f"http://{ONION}/page"))
        self.assertTrue(_is_allowed_request("data:image/png;base64,AAAA"))
        self.assertTrue(_is_allowed_request("blob:http://x/1"))
        self.assertFalse(_is_allowed_request("https://example.com/tracker.js"))
        self.assertFalse(_is_allowed_request(f"http://example.com/?ref={ONION}"))

    def test_splash_url_encodes_proxy_and_params(self):
        settings = Settings()
        settings.TOR_POOL_URL = "torpool"
        settings.TOR_POOL_PORT = 5566
        url = build_splash_url("render.png", f"http://{ONION}/a b", settings, timeout=30, extra={"full": 1})
        self.assertIn("http://splash:8050/render.png?", url)
        self.assertIn("url=http%3A%2F%2F", url)
        self.assertIn("proxy=socks5%3A%2F%2Ftorpool%3A5566", url)
        self.assertIn("full=1", url)
        self.assertIn("allowed_domains=onion", url)

    def test_splash_result_rejects_clearnet_final_url(self):
        with self.assertRaises(RenderUnavailable):
            parse_splash_result({"url": "https://example.com/", "html": "<html></html>"}, f"http://{ONION}/")
        with self.assertRaises(RenderUnavailable):
            parse_splash_result({"url": f"http://{ONION}/", "html": ""}, f"http://{ONION}/")

    def test_splash_result_accepts_onion_html_and_png(self):
        import base64

        png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
        payload = {"url": f"http://{ONION}/page", "html": "<html><body>hi</body></html>", "png": base64.b64encode(png).decode()}
        result = parse_splash_result(payload, f"http://{ONION}/", screenshot=True)
        self.assertEqual(result.engine, "splash")
        self.assertEqual(result.final_url, f"http://{ONION}/page")
        self.assertEqual(result.png, png)
        self.assertIn("hi", result.html)
        no_image = parse_splash_result({"url": f"http://{ONION}/", "html": "<p>x</p>", "png": "not-base64"}, f"http://{ONION}/", screenshot=True)
        self.assertIsNone(no_image.png)

    def test_render_page_rejects_clearnet_url(self):
        with self.assertRaises(RenderUnavailable):
            render_page("https://example.com/")
        with self.assertRaises(RenderUnavailable):
            render_page("http://" + "a" * 16 + ".onion/")


class ArchiveTests(unittest.TestCase):
    def test_archive_file_names_are_document_scoped(self):
        names = archive_files("64a1b2c3d4e5f6a7b8c9d0e1")
        self.assertEqual(names["dom"], "64a1b2c3d4e5f6a7b8c9d0e1.html")
        self.assertEqual(names["screenshot"], "64a1b2c3d4e5f6a7b8c9d0e1.png")
        self.assertEqual(names["pdf"], "64a1b2c3d4e5f6a7b8c9d0e1.pdf")

    def test_render_result_shape(self):
        result = RenderResult(url="u", final_url="u", engine="splash", html="<p>x</p>")
        self.assertIsNone(result.pdf)
        self.assertIsNone(result.png)

    def test_enqueue_failure_resets_archive_status(self):
        from types import SimpleNamespace

        updates = []

        class FakeCollection:
            def update_one(self, filt, update):
                updates.append((filt, update))
                return SimpleNamespace(matched_count=1, modified_count=1)

        class FakeDatabase:
            def __getitem__(self, key):
                return FakeCollection()

        class FailingQueueFactory:
            def get_queue(self, *args, **kwargs):
                raise RuntimeError("redis down")

        settings = Settings()
        with self.assertRaises(RuntimeError):
            enqueue_archive("64a1b2c3d4e5f6a7b8c9d0e1", FakeDatabase(), FailingQueueFactory(), settings)
        statuses = [update["$set"].get("archive_status") for _, update in updates]
        self.assertEqual(statuses, ["queued", "failed"])
        self.assertIn("Could not queue", updates[-1][1]["$set"]["archive_error"])


class TorStatsTests(unittest.TestCase):
    def test_parse_stats(self):
        values = {
            "version": "0.4.9.11\n",
            "uptime": "90061\n",
            "traffic/read": "2048\n",
            "traffic/written": "4096\n",
            "circuit-status": "1 BUILT $AA~a,$BB~b PURPOSE=GENERAL TIME_CREATED=1\n2 BUILT $CC~c PURPOSE=CIRCUIT\n3 EXTENDED $DD~d PURPOSE=GENERAL\n",
            "stream-status": "7 SUCCEEDED 1 example.onion:80\n8 FAILED 2 other.onion:80\n",
        }
        stats = parse_stats(values)
        self.assertEqual(stats["version"], "0.4.9.11")
        self.assertEqual(stats["uptime"], 90061)
        self.assertEqual(stats["traffic_read"], 2048)
        self.assertEqual(stats["traffic_written"], 4096)
        self.assertEqual(stats["circuits"]["total"], 3)
        self.assertEqual(stats["circuits"]["built"], 2)
        self.assertEqual(stats["circuits"]["purposes"], {"GENERAL": 2, "CIRCUIT": 1})
        self.assertEqual(stats["streams"]["total"], 2)
        self.assertEqual(stats["streams"]["succeeded"], 1)

    def test_control_client_speaks_protocol(self):
        replies = {
            b'AUTHENTICATE "secret"\r\n': b'250 OK\r\n',
            b"GETINFO version\r\n": b'250-version=0.4.9.11\r\n250 OK\r\n',
            b"GETINFO uptime\r\n": b"250-uptime=123\r\n250 OK\r\n",
            b"GETINFO circuit-status\r\n": (
                b"250+circuit-status=\r\n"
                b"1 BUILT $AA~a,$BB~b PURPOSE=GENERAL TIME_CREATED=1\r\n"
                b"2 BUILT $CC~c PURPOSE=HS_VANGUARDS TIME_CREATED=2\r\n"
                b".\r\n250 OK\r\n"
            ),
        }
        received = []

        def serve(conn):
            buffer = b""
            try:
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    buffer += data
                    while b"\r\n" in buffer:
                        line, buffer = buffer.split(b"\r\n", 1)
                        wire = line + b"\r\n"
                        received.append(wire)
                        conn.sendall(replies.get(wire, b"552 Unrecognized command\r\n"))
            finally:
                conn.close()

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def accept():
            conn, _ = server.accept()
            serve(conn)
            server.close()

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        client = TorControlClient("127.0.0.1", port, "secret", timeout=2.0)
        values = client.getinfos(["version", "uptime", "circuit-status"])
        self.assertEqual(values["version"], "0.4.9.11")
        self.assertEqual(values["uptime"], "123")
        parsed = parse_stats(values)
        self.assertEqual(parsed["circuits"]["total"], 2)
        self.assertEqual(parsed["circuits"]["built"], 2)
        self.assertEqual(parsed["circuits"]["purposes"], {"GENERAL": 1, "HS_VANGUARDS": 1})
        self.assertIn(b'AUTHENTICATE "secret"\r\n', received)

    def test_control_client_rejects_without_password(self):
        client = TorControlClient("torpool", 9051, "")
        with self.assertRaises(TorControlError):
            client.getinfos(["version"])

    def test_snapshot_reports_unavailable_on_connection_error(self):
        TorStatsService._cache = {"monotonic": 0.0, "data": None, "key": None}
        settings = Settings()
        settings.TOR_CONTROL_HOST = "127.0.0.1"
        settings.TOR_CONTROL_PORT = 1
        settings.TOR_CONTROL_PASSWORD = "x"
        snapshot = TorStatsService(settings).snapshot(force=True)
        self.assertFalse(snapshot["available"])
        self.assertIn("error", snapshot)


class McpProtocolTests(unittest.TestCase):
    class FakeSettings:
        APP_VERSION = "1.0.0"

    class FakeCtx:
        settings = None

        def __init__(self):
            self.settings = McpProtocolTests.FakeSettings()

    def test_initialize_and_tools_list(self):
        ctx = self.FakeCtx()
        token = {"scopes": ["read"]}
        init = handle_rpc(ctx, token, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init["result"]["serverInfo"]["name"], "poopak")
        listed = handle_rpc(ctx, token, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {tool["name"] for tool in listed["result"]["tools"]}
        self.assertGreaterEqual(len(names), 20)
        self.assertIn("search_index", names)
        self.assertIn("submit_seed", names)
        self.assertIn("get_osint_profile", names)
        self.assertIn("schedule_recrawl", names)
        self.assertEqual(len(tool_schemas()), len(names))
        templates = handle_rpc(ctx, token, {"jsonrpc": "2.0", "id": 3, "method": "resources/templates/list"})
        uris = {t["uriTemplate"] for t in templates["result"]["resourceTemplates"]}
        self.assertIn("poopak://documents/{id}", uris)
        self.assertIn("poopak://documents/{id}/screenshot", uris)
        self.assertIn("poopak://batches/{id}/events", uris)
        self.assertGreaterEqual(len(resource_templates()), 3)

    def test_notifications_return_none(self):
        ctx = self.FakeCtx()
        result = handle_rpc(ctx, {"scopes": []}, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(result)

    def test_unknown_method_and_invalid_request(self):
        ctx = self.FakeCtx()
        token = {"scopes": []}
        missing = handle_rpc(ctx, token, {"jsonrpc": "2.0", "id": 1, "method": "nope"})
        self.assertEqual(missing["error"]["code"], -32601)
        invalid = handle_rpc(ctx, token, "not-an-object")
        self.assertEqual(invalid["error"]["code"], -32600)
        bad_call = handle_rpc(ctx, token, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {}})
        self.assertEqual(bad_call["error"]["code"], -32602)

    def test_resources_read_requires_read_scope(self):
        ctx = self.FakeCtx()
        denied = handle_rpc(
            ctx,
            {"scopes": ["submit"]},
            {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "poopak://documents/x"}},
        )
        self.assertEqual(denied["error"]["code"], -32001)
        self.assertIn("read", denied["error"]["message"])
        no_scope = handle_rpc(
            ctx,
            {"scopes": []},
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "poopak://documents/x"}},
        )
        self.assertEqual(no_scope["error"]["code"], -32001)

    def test_screenshot_path_rejects_traversal(self):
        from application.mcp.tools import screenshot_path

        settings = Settings()
        settings.SCREENSHOT_UPLOAD_DIR = "/tmp/screens/"
        self.assertIsNone(screenshot_path(settings, "../etc/passwd"))
        self.assertIsNone(screenshot_path(settings, "a/b"))
        self.assertIsNone(screenshot_path(settings, ""))
        self.assertEqual(screenshot_path(settings, "abc123"), "/tmp/screens/abc123.png")

    def test_scope_enforced_before_handler(self):
        ctx = self.FakeCtx()
        token = {"scopes": []}
        read_result = call_tool(ctx, token, "search_index", {"query": "test"})
        self.assertTrue(read_result["isError"])
        self.assertIn("read", read_result["content"][0]["text"])
        admin_result = call_tool(ctx, token, "cancel_job", {"batch_id": "x"})
        self.assertTrue(admin_result["isError"])
        self.assertIn("admin", admin_result["content"][0]["text"])
        write_result = call_tool(ctx, token, "submit_seed", {"urls": [f"http://{ONION}"]})
        self.assertTrue(write_result["isError"])
        self.assertIn("submit", write_result["content"][0]["text"])

    def test_unknown_tool_raises_jsonrpc_error(self):
        from application.mcp.tools import JsonRpcError

        with self.assertRaises(JsonRpcError) as caught:
            call_tool(self.FakeCtx(), {"scopes": ["read", "submit", "admin"]}, "does_not_exist", {})
        self.assertEqual(caught.exception.code, -32602)
        self.assertIn("Unknown tool", caught.exception.message)

    def test_tool_definitions_declare_scopes(self):
        from application.mcp import tools

        by_name = {item["name"]: item for item in tools.TOOL_DEFINITIONS}
        self.assertEqual(by_name["search_index"]["scope"], "read")
        self.assertEqual(by_name["submit_seed"]["scope"], "submit")
        self.assertEqual(by_name["pause_job"]["scope"], "admin")
        self.assertEqual(by_name["run_scanner"]["scope"], "admin")
        self.assertEqual(by_name["get_osint_profile"]["scope"], "read")


if __name__ == "__main__":
    unittest.main()


class NanoWalletProfileTests(unittest.TestCase):
    NANO = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"

    def _service(self):
        service = EnrichmentService({"documents": mock.MagicMock()})
        doc = {"url": "http://example.onion/", "addresses": {"nano": [self.NANO]}, "body": ""}
        service._find = mock.MagicMock(return_value=[doc])
        return service

    def test_profile_by_nano_address(self):
        service = self._service()
        profile = service.osint_profile(self.NANO)
        query = service._find.call_args[0][0]
        self.assertEqual(query, {"$or": [{"enrichment.wallets.nano": self.NANO}, {"addresses.nano": self.NANO}]})
        self.assertEqual(profile["match_type"], "wallet_nano")
        self.assertEqual(profile["wallets"]["nano"], [self.NANO])

    def test_profile_by_old_xrb_prefix_finds_nano_form(self):
        service = self._service()
        service.osint_profile("xrb_" + self.NANO[5:])
        query = service._find.call_args[0][0]
        self.assertEqual(query["$or"][0], {"enrichment.wallets.nano": self.NANO})

