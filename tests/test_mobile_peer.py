import asyncio
import datetime as dt
import importlib.util
import ipaddress
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    CRYPTOGRAPHY_AVAILABLE = True
except ImportError:  # The HTTPS fixture is optional like the MCP extra.
    CRYPTOGRAPHY_AVAILABLE = False

from labops import mobile_peer


class _GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 - stdlib hook name
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            payload = None
        self.server.calls.append({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "body": payload,
        })
        response = self.server.responses.pop(0) if self.server.responses else {"kind": "ok"}
        if response["kind"] == "redirect":
            location = f"https://127.0.0.1:{self.server.server_port}{self.path}"
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if response["kind"] == "error":
            raw = response.get("body", "gateway-secret")
            self.send_response(response.get("status", 500))
            self.send_header("Content-Type", "application/json")
            encoded = raw.encode("utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return
        result = response.get("result", {
            "ok": True,
            "path": self.path,
            "requestId": payload.get("requestId") if isinstance(payload, dict) else None,
        })
        encoded = json.dumps(result).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_args):
        return


class _HTTPSGateway:
    def __init__(self):
        self._temporary = tempfile.TemporaryDirectory()
        root = Path(self._temporary.name)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1))
            .not_valid_after(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        key_path = root / "key.pem"
        cert_path = root / "cert.pem"
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ))
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.cert_path = cert_path

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=cert_path, keyfile=key_path)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.server.calls = []
        self.server.responses = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self):
        return f"https://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self._temporary.cleanup()


@unittest.skipUnless(importlib.util.find_spec("mcp"), "mcp not installed")
class MobilePeerStdioTests(unittest.TestCase):
    def test_real_stdio_lists_the_four_scoped_tools(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def run_client():
            environment = {
                **os.environ,
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "LABOPS_PEER_ORIGIN": "https://127.0.0.1",
                "LABOPS_PEER_THREAD": "fixture-thread",
                "LABOPS_PEER_TOKEN": "labops_peer_fixture",
            }
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "labops.mobile_peer"],
                env=environment,
            )
            async with stdio_client(parameters) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    return sorted(tool.name for tool in result.tools)

        self.assertEqual(
            asyncio.run(run_client()),
            ["forward_my_reply", "list_handoff_partners", "receive_handoff", "reply_to_handoff"],
        )


@unittest.skipUnless(CRYPTOGRAPHY_AVAILABLE, "cryptography not installed")
class MobilePeerGatewayTests(unittest.TestCase):
    def setUp(self):
        self.gateway = _HTTPSGateway()
        self.addCleanup(self.gateway.close)
        self.environment = {
            "LABOPS_PEER_ORIGIN": self.gateway.origin,
            "LABOPS_PEER_THREAD": "fixture-thread",
            "LABOPS_PEER_TOKEN": "labops_peer_fixture_token",
        }

    def call(self, action, payload):
        with patch.dict(os.environ, self.environment, clear=False):
            # The test certificate is intentionally local and self-signed. The
            # request still traverses a real TLS socket; production verification
            # is left to the host's normal CA configuration.
            with patch("ssl._create_default_https_context", ssl._create_unverified_context):
                return mobile_peer.request_gateway(action, payload)

    def test_four_actions_bind_path_thread_and_token(self):
        requests = [
            ("claim", {}),
            ("reply", {"requestId": "req-1", "text": "line one\nline two", "threadId": "attacker"}),
            ("partners", {}),
            ("forward", {"requestId": "req-1", "targetId": "target-2"}),
        ]
        for action, payload in requests:
            result = self.call(action, payload)
            self.assertTrue(result["ok"])

        self.assertEqual(len(self.gateway.server.calls), 4)
        for (action, _), call in zip(requests, self.gateway.server.calls):
            self.assertEqual(call["path"], f"/mobile/v2/peer/{action}")
            self.assertEqual(call["authorization"], "Bearer labops_peer_fixture_token")
            self.assertEqual(call["body"]["threadId"], "fixture-thread")
        self.assertEqual(self.gateway.server.calls[1]["body"]["requestId"], "req-1")
        self.assertEqual(self.gateway.server.calls[1]["body"]["text"], "line one\nline two")

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "mcp not installed")
    def test_real_stdio_tool_calls_reach_the_four_gateway_paths(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def run_client():
            environment = {
                **os.environ,
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "LABOPS_PEER_ORIGIN": self.gateway.origin,
                "LABOPS_PEER_THREAD": "fixture-thread",
                "LABOPS_PEER_TOKEN": "labops_peer_fixture_token",
                "SSL_CERT_FILE": str(self.gateway.cert_path),
            }
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "labops.mobile_peer"],
                env=environment,
            )
            async with stdio_client(parameters) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    await session.call_tool("receive_handoff", arguments={})
                    await session.call_tool("reply_to_handoff", arguments={"request_id": "req-stdio", "text": "reply"})
                    await session.call_tool("list_handoff_partners", arguments={})
                    await session.call_tool("forward_my_reply", arguments={
                        "request_id": "req-stdio", "target_id": "target-stdio",
                    })

        asyncio.run(run_client())
        self.assertEqual([call["path"] for call in self.gateway.server.calls], [
            "/mobile/v2/peer/claim",
            "/mobile/v2/peer/reply",
            "/mobile/v2/peer/partners",
            "/mobile/v2/peer/forward",
        ])
        self.assertTrue(all(call["authorization"] == "Bearer labops_peer_fixture_token"
                             for call in self.gateway.server.calls))
        self.assertTrue(all(call["body"]["threadId"] == "fixture-thread"
                             for call in self.gateway.server.calls))
        self.assertEqual(self.gateway.server.calls[1]["body"]["requestId"], "req-stdio")
        self.assertEqual(self.gateway.server.calls[3]["body"]["targetId"], "target-stdio")

    def test_redirect_is_not_followed_and_error_body_is_not_exposed(self):
        self.gateway.server.responses = [{"kind": "redirect"}]
        with self.assertRaisesRegex(ValueError, "^peer_http_302$"):
            self.call("reply", {"requestId": "req-redirect", "text": "fixture-secret"})
        self.assertEqual(len(self.gateway.server.calls), 1)

        secret = "labops_peer_fixture_token"
        self.gateway.server.responses = [{
            "kind": "error",
            "status": 500,
            "body": json.dumps({"error": secret, "thread": "fixture-thread", "text": "private"}),
        }]
        with self.assertRaisesRegex(ValueError, "^peer_http_500$") as caught:
            self.call("reply", {"requestId": "req-error", "text": "private"})
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn("fixture-thread", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))

    def test_non_https_and_header_injection_are_rejected(self):
        with patch.dict(os.environ, {**self.environment, "LABOPS_PEER_ORIGIN": "http://127.0.0.1"}, clear=False):
            with self.assertRaisesRegex(ValueError, "^peer_configuration_invalid$"):
                mobile_peer.request_gateway("claim", {})
        with patch.dict(os.environ, {**self.environment, "LABOPS_PEER_THREAD": "t" * 160}, clear=False):
            self.assertTrue(self.call("claim", {})["ok"])
        with patch.dict(os.environ, {**self.environment, "LABOPS_PEER_TOKEN": "labops_peer_ok\r\nX-Leak: yes"}, clear=False):
            with self.assertRaisesRegex(ValueError, "^peer_configuration_invalid$"):
                mobile_peer.request_gateway("claim", {})
        with self.assertRaisesRegex(ValueError, "^peer_request_invalid$"):
            self.call("not-an-action", {})
        with self.assertRaisesRegex(ValueError, "^peer_request_invalid$"):
            self.call("claim", [])
        with self.assertRaisesRegex(ValueError, "^peer_request_invalid$"):
            self.call([], {})
        with self.assertRaisesRegex(ValueError, "^peer_configuration_invalid$"):
            with patch.dict(os.environ, {**self.environment, "LABOPS_PEER_ORIGIN": "https://127.0.0.1:not-a-port"}, clear=False):
                mobile_peer.request_gateway("claim", {})

    def test_reconnect_reuses_the_same_request_id_after_transport_failure(self):
        self.gateway.server.responses = [
            {"kind": "error", "status": 503, "body": "gateway-secret"},
            {"kind": "ok"},
        ]
        payload = {"requestId": "same-request", "text": "resume me"}
        with self.assertRaisesRegex(ValueError, "^peer_http_503$"):
            self.call("reply", payload)
        self.assertTrue(self.call("reply", payload)["ok"])
        self.assertEqual([call["body"]["requestId"] for call in self.gateway.server.calls],
                         ["same-request", "same-request"])


if __name__ == "__main__":
    unittest.main()
