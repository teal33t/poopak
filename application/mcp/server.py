"""MCP JSON-RPC 2.0 protocol handler shared by the HTTP endpoint and stdio CLI."""

import logging
from typing import Any, Dict, List, Optional

from application.mcp.tools import JsonRpcError, call_tool, read_resource, resource_templates, tool_schemas

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "poopak"


def _error(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
    if data is not None:
        payload["error"]["data"] = data
    return payload


def handle_rpc(ctx, token: Dict[str, Any], request: Any) -> Optional[Dict[str, Any]]:
    """
    Handle one JSON-RPC message.

    Args:
        ctx: McpContext
        token: Authenticated API token document (scopes enforced per tool)
        request: Parsed JSON-RPC request object

    Returns:
        Response object, or None for notifications (HTTP answers 202)
    """
    if not isinstance(request, dict):
        return _error(None, -32600, "Invalid Request")
    method = request.get("method")
    req_id = request.get("id")
    params = request.get("params") if isinstance(request.get("params"), dict) else {}
    is_notification = "id" not in request

    def ok(result: Any) -> Optional[Dict[str, Any]]:
        return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": result}

    if not isinstance(method, str) or not method:
        return None if is_notification else _error(req_id, -32600, "Invalid Request: method missing")

    try:
        if method == "initialize":
            requested = params.get("protocolVersion")
            return ok(
                {
                    "protocolVersion": requested if isinstance(requested, str) and requested else PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": str(getattr(ctx.settings, "APP_VERSION", "1.0.0") or "1.0.0"),
                    },
                    "instructions": (
                        "Poopak Tor onion index. Read tools: search_index, get_document, get_screenshot, "
                        "list_directory, get_stats, get_document_links, get_subjects, get_provenance, "
                        "get_osint_profile, export_document_json, get_relationship_graph, get_job_status, watch_job. "
                        "submit_seed/schedule_recrawl need a token with the submit scope; cancel/pause/resume/retry/run_scanner need admin."
                    ),
                }
            )
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": tool_schemas()})
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(name, str) or not name:
                return None if is_notification else _error(req_id, -32602, "Invalid params: tool name required")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return None if is_notification else _error(req_id, -32602, "Invalid params: arguments must be an object")
            return ok(call_tool(ctx, token, name, arguments))
        if method == "resources/list":
            return ok({"resources": []})
        if method == "resources/templates/list":
            return ok({"resourceTemplates": resource_templates()})
        if method == "resources/read":
            if "read" not in (token.get("scopes") or []):
                return None if is_notification else _error(req_id, -32001, "Token lacks the 'read' scope required for resources")
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                return None if is_notification else _error(req_id, -32602, "Invalid params: uri required")
            return ok(read_resource(ctx, uri))
        return None if is_notification else _error(req_id, -32601, f"Method not found: {method}")
    except JsonRpcError as exc:
        return None if is_notification else _error(req_id, exc.code, exc.message, exc.data)
    except Exception as exc:
        logger.exception(f"MCP request failed ({method}): {exc}")
        return None if is_notification else _error(req_id, -32603, f"Internal error: {exc}")


def handle_http_message(ctx, token: Dict[str, Any], payload: Any):
    """Handle a JSON-RPC message or batch; returns a response dict or None (HTTP 202)."""
    if isinstance(payload, list):
        if not payload:
            return _error(None, -32600, "Invalid Request: empty batch")
        responses: List[Dict[str, Any]] = [response for response in (handle_rpc(ctx, token, item) for item in payload) if response is not None]
        return responses or None
    return handle_rpc(ctx, token, payload)
