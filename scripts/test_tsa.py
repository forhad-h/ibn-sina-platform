#!/usr/bin/env python3
"""A time-stamping authority for tests only: RFC 3161 over HTTP, signing with a key made at start-up.

CI uses it to check the real signing path (``IBN_SINA_BRIEFING_TIMESTAMP_URL`` and pyHanko's HTTP client) end to
end, without a public authority. It writes its root certificate to --roots, which the service trusts through
``IBN_SINA_BRIEFING_TRUST_ROOTS``. Never use it for anything real: its key lives in memory and nothing audits it.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from asn1crypto import keys as asn1_keys
from asn1crypto import x509 as asn1_x509
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pyhanko.sign.timestamps import DummyTimeStamper
from pyhanko_certvalidator.registry import SimpleCertificateStore

CONTENT_TYPE = "application/timestamp-reply"


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Ibn Sina CI"),
                      x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def build(roots_path: str) -> DummyTimeStamper:
    now = datetime.now(UTC)
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root = (x509.CertificateBuilder().subject_name(_name("CI timestamp root")).issuer_name(_name("CI timestamp root"))
            .public_key(root_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .sign(root_key, hashes.SHA256()))
    tsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    tsa = (x509.CertificateBuilder().subject_name(_name("CI time stamping authority")).issuer_name(root.subject)
           .public_key(tsa_key.public_key()).serial_number(x509.random_serial_number())
           .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=365))
           .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
           .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                                        data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                        crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
           .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
           .sign(root_key, hashes.SHA256()))
    with open(roots_path, "wb") as fh:
        fh.write(root.public_bytes(serialization.Encoding.PEM))
    store = SimpleCertificateStore()
    store.register(asn1_x509.Certificate.load(root.public_bytes(serialization.Encoding.DER)))
    return DummyTimeStamper(
        tsa_cert=asn1_x509.Certificate.load(tsa.public_bytes(serialization.Encoding.DER)),
        tsa_key=asn1_keys.PrivateKeyInfo.load(tsa_key.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())),
        certs_to_embed=store)


def handler_for(stamper: DummyTimeStamper):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802 - the name http.server expects
            from asn1crypto import tsp

            body = self.rfile.read(int(self.headers.get("content-length", 0)))
            try:
                req = tsp.TimeStampReq.load(body)
                reply = stamper.request_tsa_response(req)
            except Exception as exc:  # noqa: BLE001 - a test server: any bad request is a 400
                self.send_response(400)
                self.send_header("content-length", "0")
                self.end_headers()
                self.log_message("bad timestamp request: %s", exc)
                return
            data = reply.dump()
            self.send_response(200)
            self.send_header("content-type", CONTENT_TYPE)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt: str, *args) -> None:
            print(f"test-tsa: {fmt % args}", flush=True)

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8318)
    ap.add_argument("--roots", default="/tmp/tsa-roots.pem", help="where to write the authority's root certificate")
    args = ap.parse_args()
    stamper = build(args.roots)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(stamper))
    print(f"test-tsa: listening on http://127.0.0.1:{args.port}, root in {args.roots}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
