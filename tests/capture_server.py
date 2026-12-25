"""A capture-policy server as the control plane validates it, with or without the transcript
flag (FB-2166): ``CaptureServer(transcript_support)``."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

PATCH_KEYS = {"expected_revision", "scope", "source", "device_id", "mode"}
ACK_KEYS = {"revision", "source", "device_id", "mode", "status"}


class CaptureServer:
    """whoami, telemetry status and the capture policy, as the server validates it: an older one
    (``transcript_support=False``) answers 422 to any key it does not know; a newer one stores
    ``transcript`` (false when the key is missing) and returns it in ``effective``. ``override``:
    the workspace's policy keeps the transcript flag false whatever is asked."""

    def __init__(self, transcript_support: bool, override: bool = False):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.mode, self.transcript, self.revision = "local", False, 1
        self.support, self.override = transcript_support, override
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n)) if n else None

            def _effective(self):
                effective = {"mode": fake.mode, "revision": fake.revision}
                if fake.support:
                    effective["transcript"] = fake.transcript
                return {"revision": fake.revision, "effective": effective}

            def _known(self, body, keys):
                allowed = keys | ({"transcript"} if fake.support else set())
                return set(body) <= allowed

            def do_GET(self):  # noqa: N802
                fake.calls.append(("GET", self.path, None))
                if self.headers.get("Authorization") != "Bearer sk_good":
                    return self._send(401, {})
                if self.path.startswith("/v1/auth/whoami"):
                    return self._send(200, {"email": "dev@example.com", "scopes": ["sessions:write"], "slug": "acme"})
                if self.path.startswith("/v1/sessions/capture-policy"):
                    return self._send(200, self._effective())
                if self.path.startswith("/v1/sessions/usage/telemetry/status"):
                    return self._send(200, {"enabled": True})
                return self._send(404, {})

            def do_PATCH(self):  # noqa: N802
                body = self._body()
                fake.calls.append(("PATCH", self.path, body))
                if not self._known(body, PATCH_KEYS):
                    return self._send(422, {"detail": "extra fields not permitted"})
                fake.revision += 1
                fake.mode = body["mode"]
                fake.transcript = body.get("transcript", False) is True and not fake.override
                return self._send(200, self._effective())

            def do_POST(self):  # noqa: N802
                body = self._body()
                fake.calls.append(("POST", self.path, body))
                if not self._known(body, ACK_KEYS):
                    return self._send(422, {"detail": "extra fields not permitted"})
                return self._send(200, {})

            def log_message(self, *_):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def bodies(self, method: str) -> list[dict]:
        return [b for m, p, b in self.calls if m == method and "capture-policy" in p]
