"""Scoped stdio MCP connector for a user-configured Labops agent inbox."""
from __future__ import annotations

import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_PEER_ACTIONS = frozenset({"claim", "reply", "partners", "forward"})
_MAX_THREAD_LENGTH = 160
_MAX_TOKEN_LENGTH = 256


class _SameOriginOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_gateway(action, payload):
    if not isinstance(action, str) or action not in _PEER_ACTIONS or not isinstance(payload, dict):
        raise ValueError("peer_request_invalid")
    origin = os.environ.get("LABOPS_PEER_ORIGIN", "").rstrip("/")
    try:
        parsed = urlsplit(origin)
        parsed.port  # Force malformed ports to fail at configuration validation.
    except ValueError:
        raise ValueError("peer_configuration_invalid") from None
    thread = os.environ.get("LABOPS_PEER_THREAD", "")
    token = os.environ.get("LABOPS_PEER_TOKEN", "")
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment or not thread
            or len(thread) > _MAX_THREAD_LENGTH or "\0" in thread
            or not token.startswith("labops_peer_") or len(token) > _MAX_TOKEN_LENGTH
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in token)):
        raise ValueError("peer_configuration_invalid")
    try:
        encoded = json.dumps({**payload, "threadId": thread}).encode()
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("peer_request_invalid") from None
    try:
        req = Request(f"{origin}/mobile/v2/peer/{action}",
                      data=encoded,
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                               "Accept": "application/json"})
        with build_opener(_SameOriginOnly()).open(req, timeout=15) as response:
            result = json.loads(response.read(256 * 1024))
            if not isinstance(result, dict):
                raise ValueError("peer_response_invalid")
            return result
    except HTTPError as exc:
        exc.close()
        raise ValueError(f"peer_http_{exc.code}") from None
    except (URLError, OSError, UnicodeError, ValueError):
        raise ValueError("peer_gateway_unavailable") from None


def main():
    from mcp.server import MCPServer

    server = MCPServer(name="labops-peer", version="2.0.0")

    @server.tool()
    def receive_handoff() -> dict:
        """Read work for this target and handle it here. On replay resume the same request; never re-send it into this chat."""
        return request_gateway("claim", {})

    @server.tool()
    def reply_to_handoff(request_id: str, text: str) -> dict:
        """Return the response for an already claimed request to its originating phone."""
        return request_gateway("reply", {"requestId": request_id, "text": text})

    @server.tool()
    def list_handoff_partners() -> dict:
        """List destination aliases this phone has explicitly linked."""
        return request_gateway("partners", {})

    @server.tool()
    def forward_my_reply(request_id: str, target_id: str) -> dict:
        """Propose sending your recorded reply via the phone's relay and approval policy."""
        return request_gateway("forward", {"requestId": request_id, "targetId": target_id})

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
