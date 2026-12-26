"""
MCP Streamable HTTP endpoint (JSON-RPC 2.0 over POST /mcp).

Authentication: ``Authorization: Bearer <api token>``; the token's scopes gate
each tool (read / submit / admin). CSRF is not applicable (stateless tokens).
"""

import logging

from flask import Response, current_app, jsonify, request

from application.mcp.server import handle_http_message

from . import mcpbp

logger = logging.getLogger(__name__)


def _bearer_token() -> str:
    header = request.headers.get("Authorization", "")
    parts = header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return ""


def _unauthorized():
    response = jsonify({"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Missing or invalid bearer token"}})
    response.status_code = 401
    response.headers["WWW-Authenticate"] = "Bearer"
    return response


@mcpbp.route("/mcp", methods=["POST"])
def mcp_endpoint():
    """Handle one JSON-RPC request (or batch) from an MCP client."""
    raw_token = _bearer_token()
    if not raw_token:
        return _unauthorized()
    token_doc = current_app.api_token_service.authenticate(raw_token)
    if token_doc is None:
        return _unauthorized()
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}), 400
    ctx = getattr(current_app, "mcp_context", None)
    if ctx is None:
        from application.mcp.context import McpContext

        ctx = McpContext(current_app.settings)
    response = handle_http_message(ctx, token_doc, payload)
    if response is None:
        return Response(status=202)
    return jsonify(response)


@mcpbp.route("/mcp", methods=["GET", "DELETE", "PUT"])
def mcp_other_methods():
    """No SSE stream is offered; only POST JSON-RPC."""
    response = jsonify({"error": "Use POST /mcp with JSON-RPC 2.0; no GET event stream is offered"})
    response.status_code = 405
    response.headers["Allow"] = "POST"
    return response
