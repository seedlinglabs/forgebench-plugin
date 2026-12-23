"""The plugin's own HTTPS calls behind a private CA: refused without FORGEBENCH_CA_BUNDLE, reached with it."""

from __future__ import annotations

import http.server
import os
import shutil
import ssl
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import forgebench_otel  # noqa: E402
import forgebench_scan  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")


class _Ok(http.server.BaseHTTPRequestHandler):
    def _reply(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.send_header("Content-Length", "11")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    do_GET = do_POST = _reply

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def deployment(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    (d / "ca.cnf").write_text("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=v3\n[dn]\nCN=Test Private CA\n"
                              "[v3]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
                              "subjectKeyIdentifier=hash\n")
    (d / "leaf.ext").write_text("subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth\n"
                                "basicConstraints=CA:FALSE\nauthorityKeyIdentifier=keyid\n")
    for args in (["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days",
                  "30", "-config", "ca.cnf"],
                 ["req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr",
                  "-subj", "/CN=localhost"],
                 ["x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
                  "-out", "leaf.pem", "-days", "30", "-extfile", "leaf.ext"]):
        subprocess.run(["openssl", *args], cwd=d, check=True, capture_output=True)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(d / "leaf.pem", d / "leaf.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://localhost:{server.server_port}", str(d / "ca.pem")
    server.shutdown()


def test_without_the_bundle_the_private_ca_is_refused(deployment, monkeypatch):
    url, _ = deployment
    monkeypatch.delenv("FORGEBENCH_CA_BUNDLE", raising=False)
    with pytest.raises(urllib.error.URLError, match="(?i)certificate"):
        forgebench_otel.http(f"{url}/v1/auth/whoami")
    with pytest.raises(urllib.error.URLError, match="(?i)certificate"):
        forgebench_scan.upload(f"{url}/upload", "fbscan_x", b"{}")


def test_with_the_bundle_telemetry_setup_and_scan_upload_reach_it(deployment, monkeypatch):
    url, ca = deployment
    monkeypatch.setenv("FORGEBENCH_CA_BUNDLE", ca)
    assert forgebench_otel.http(f"{url}/v1/auth/whoami") is not None
    assert forgebench_scan.upload(f"{url}/upload", "fbscan_x", b"{}")[0] == 200


def _reached(url: str) -> None:
    assert forgebench_otel.http(f"{url}/v1/auth/whoami") is not None
    assert forgebench_scan.upload(f"{url}/upload", "fbscan_x", b"{}")[0] == 200


@pytest.mark.parametrize("bundle", [False, True], ids=["no-bundle", "with-another-bundle"])
@pytest.mark.parametrize("variable", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_the_openssl_variables_still_work(deployment, monkeypatch, tmp_path, variable, bundle):
    """A private CA named the way Python reads it worked before the bundle existed, and must still."""
    url, ca = deployment
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "FORGEBENCH_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    if variable == "SSL_CERT_DIR":  # each certificate named after its subject hash
        subject = subprocess.run(["openssl", "x509", "-hash", "-noout", "-in", ca], check=True,
                                 capture_output=True, text=True).stdout.strip()
        (tmp_path / f"{subject}.0").write_bytes(Path(ca).read_bytes())
        ca = str(tmp_path)
    monkeypatch.setenv(variable, ca)
    if bundle:
        other = tmp_path / "other.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tmp_path / "o.key"),
                        "-out", str(other), "-days", "30", "-subj", "/CN=Unrelated CA"], check=True,
                       capture_output=True)
        monkeypatch.setenv("FORGEBENCH_CA_BUNDLE", str(other))
    _reached(url)


def test_the_scanner_dials_with_pythons_context_when_no_bundle_is_set():
    scripts = str(Path(__file__).resolve().parents[1] / "scripts")
    code = f"import sys; sys.path.insert(0, {scripts!r}); import forgebench_scan as s; print(type(s.common.ssl_context()).__module__)"
    env = {k: v for k, v in os.environ.items() if k != "FORGEBENCH_CA_BUNDLE"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout
    assert out.strip() == "ssl"
