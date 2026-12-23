"""TLS for the plugin's own HTTPS calls. Python 3.10+, stdlib and the vendored truststore.

Without ``FORGEBENCH_CA_BUNDLE`` this is Python's default context, so whatever a machine trusted
before (``SSL_CERT_FILE``, ``SSL_CERT_DIR``) it still trusts. With it, roots are only added: the OS
trust store, what those two variables name, and the bundle. Verification is never switched off.
"""

from __future__ import annotations

import contextlib
import os
import re
import ssl
import sys
from pathlib import Path


def bundle_problem() -> str | None:
    """Why ``FORGEBENCH_CA_BUNDLE`` adds no root, or None."""
    bundle = os.environ.get("FORGEBENCH_CA_BUNDLE")
    if not bundle:
        return None
    try:
        ssl.create_default_context().load_verify_locations(cafile=bundle)
    except (OSError, ValueError):
        return f"FORGEBENCH_CA_BUNDLE ({bundle}) can't be read as certificates, so it adds nothing"
    return None


def context() -> ssl.SSLContext:
    bundle = os.environ.get("FORGEBENCH_CA_BUNDLE")
    if not bundle:
        return ssl.create_default_context()
    if problem := bundle_problem():
        print(f"forgebench: warning: {problem}", file=sys.stderr)
    vendor = str(Path(__file__).resolve().parent / "_vendor")
    if vendor not in sys.path:
        sys.path.append(vendor)
    try:
        import truststore

        verify = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        verify = ssl.create_default_context()
    # A directory is read file by file: the OS verifier on macOS and Windows takes no directory.
    named = [bundle, os.environ.get("SSL_CERT_FILE")]
    for directory in filter(None, os.environ.get("SSL_CERT_DIR", "").split(os.pathsep)):
        named += (str(entry) for entry in Path(directory).glob("*.*") if re.fullmatch(r"[0-9a-f]{8}\.\d+", entry.name))
    for path in filter(None, named):
        with contextlib.suppress(OSError):  # an unreadable extra root: keep the rest
            verify.load_verify_locations(cafile=path)
    return verify
