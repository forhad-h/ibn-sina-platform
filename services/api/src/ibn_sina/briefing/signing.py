"""Digital signatures for briefing PDFs (README section 9: "digitally signed for authenticity").

Each PDF is *certified* (PAdES, DocMDP "no changes"): any edit after signing shows up as a broken or
modified signature in a PDF reader and in :func:`verify`. The signer is a PKCS#12 bundle configured with
``IBN_SINA_BRIEFING_SIGNING_KEY``. Without one, a self-signed development certificate is created on first
use under the data directory, which proves integrity (the file was not changed) but not identity: a
reader will call the signer untrusted until an organisation certificate is configured.

A briefing counts as this deployment's (``trusted``) when its signer is the configured certificate, or chains
to a CA certificate in the configured bundle and names the same organisation (so a briefing signed before the
certificate was renewed still verifies, and another customer of the same CA does not), or chains to a root in
``IBN_SINA_BRIEFING_TRUST_ROOTS`` (a PEM file the operator adds, for example the previous CA after a change).

With ``IBN_SINA_BRIEFING_TIMESTAMP_URL`` set to a time-stamping authority (RFC 3161), each signature also carries
a trusted time. Verification then checks the signing certificate as it stood at that time, so briefings signed
before the certificate expired keep verifying afterwards. Without one, a signature is checked against the
certificate's dates as of the check, and reads as untrusted once the certificate expires.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Any

log = logging.getLogger(__name__)

FIELD_NAME = "IbnSinaSignature"
DEV_SUBJECT = "Ibn Sina development signer (self-signed)"


@dataclass
class SignatureInfo:
    field: str
    signer: str
    signed_at: str | None
    certified: bool
    self_signed: bool
    timestamped_at: str | None = None  # the time-stamping authority's time, when one is configured

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VerifyResult:
    signed: bool
    intact: bool = False  # the signed bytes hash to what the signature says
    valid: bool = False  # the signature is cryptographically valid for the signer's key
    trusted: bool = False  # the signer chains to this deployment's signing certificate
    covers_whole_file: bool = False  # nothing was appended after signing
    modified: bool = False
    signer: str | None = None
    signed_at: str | None = None
    timestamped_at: str | None = None  # a trusted time from a time-stamping authority, if the signature carries one
    detail: str = ""

    @property
    def authentic(self) -> bool:
        """Signed by this deployment and unchanged since."""
        return self.signed and self.intact and self.valid and self.trusted and not self.modified

    def to_dict(self) -> dict:
        return {**asdict(self), "authentic": self.authentic}


class BriefingSigner:
    def __init__(self, key_path: str | Path | None, password: str | None, data_dir: str | Path,
                 trust_roots: str | Path | None = None, timestamp_url: str | None = None,
                 timestamper: Any | None = None) -> None:
        self.key_path = Path(key_path) if key_path else Path(data_dir) / "signing" / "dev-signer.p12"
        self.password = password.encode() if password else None
        self.self_signed = not key_path
        self.trust_roots_path = Path(trust_roots) if trust_roots else None
        self.timestamp_url = timestamp_url or None
        self._timestamper = timestamper
        self._signer = None
        self._lock = Lock()

    def _load(self):
        with self._lock:
            if self._signer is None:
                from pyhanko.sign import signers

                if not self.key_path.exists():
                    if not self.self_signed:
                        raise FileNotFoundError(f"signing key not found: {self.key_path}")
                    _write_dev_pkcs12(self.key_path, self.password)
                self._signer = signers.SimpleSigner.load_pkcs12(str(self.key_path), passphrase=self.password)
                if self._signer is None:
                    raise ValueError(f"could not load signing key {self.key_path}")
            return self._signer

    @property
    def signer_name(self) -> str:
        return self._load().signing_cert.subject.human_friendly

    def _organisation_cas(self) -> list:
        """The CA certificates that came with the configured bundle (its issuing chain)."""
        signer = self._load()
        out = []
        for cert in signer.cert_registry:
            bc = cert.basic_constraints_value
            if cert != signer.signing_cert and bc is not None and bc["ca"].native:
                out.append(cert)
        return out

    def _timestamp_roots(self) -> list:
        """Roots for the time-stamping authority's own certificate: the operator's extra roots."""
        return self._extra_roots()

    def _extra_roots(self) -> list:
        if not self.trust_roots_path:
            return []
        from asn1crypto import pem
        from asn1crypto import x509 as asn1_x509

        data = self.trust_roots_path.read_bytes()
        if not pem.detect(data):
            return [asn1_x509.Certificate.load(data)]
        return [asn1_x509.Certificate.load(der) for _, _, der in pem.unarmor(data, multiple=True)]

    def timestamper(self):
        """The time-stamping authority client, when one is configured (or one handed in, for tests)."""
        if self._timestamper is None and self.timestamp_url:
            from pyhanko.sign.timestamps import HTTPTimeStamper

            self._timestamper = HTTPTimeStamper(self.timestamp_url)
        return self._timestamper

    def check_validity(self, when: datetime | None = None) -> None:
        """Refuse a signing certificate that is expired or not yet valid: such a signature would never verify."""
        cert = self._load().signing_cert
        now = when or datetime.now(UTC)
        start, end = cert.not_valid_before, cert.not_valid_after
        if now < start:
            raise ValueError(f"the briefing signing certificate is not valid until {start.isoformat()}")
        if now > end:
            raise ValueError(f"the briefing signing certificate expired on {end.isoformat()}")

    def sign(self, pdf: bytes, *, reason: str = "Machine-generated intelligence briefing",
             location: str = "Ibn Sina") -> tuple[bytes, SignatureInfo]:
        from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
        from pyhanko.sign import signers
        from pyhanko.sign.fields import MDPPerm

        signer = self._load()
        self.check_validity()
        meta = signers.PdfSignatureMetadata(
            field_name=FIELD_NAME, certify=True, docmdp_permissions=MDPPerm.NO_CHANGES,
            reason=reason, location=location, name="Ibn Sina",
        )
        from pyhanko.sign.timestamps import TimestampRequestError

        stamper = self.timestamper()
        try:
            out = signers.sign_pdf(IncrementalPdfFileWriter(BytesIO(pdf)), meta, signer=signer, timestamper=stamper)
        except TimestampRequestError as exc:
            # a briefing still goes out when the authority is down; it just carries no trusted time
            log.warning("the time-stamping authority could not be reached (%s); signing without a trusted time", exc)
            stamper = None
            out = signers.sign_pdf(IncrementalPdfFileWriter(BytesIO(pdf)), meta, signer=signer)
        pdf_out = out.getvalue()
        stamped = None
        if stamper is not None:
            stamped = self.verify(pdf_out).timestamped_at
            if not stamped:
                log.warning("the time-stamping authority's time on %s did not check out", FIELD_NAME)
        return pdf_out, SignatureInfo(
            field=FIELD_NAME, signer=signer.signing_cert.subject.human_friendly,
            signed_at=datetime.now(UTC).isoformat(), certified=True, self_signed=self.self_signed,
            timestamped_at=stamped,
        )

    def verify(self, pdf: bytes) -> VerifyResult:
        from pyhanko.pdf_utils.reader import PdfFileReader
        from pyhanko.sign.validation import validate_pdf_signature
        from pyhanko_certvalidator import ValidationContext

        try:
            reader = PdfFileReader(BytesIO(pdf), strict=False)
            sigs = reader.embedded_signatures
        except Exception as exc:  # noqa: BLE001 - any parse failure means "not a valid signed PDF"
            return VerifyResult(signed=False, detail=f"not a readable PDF: {exc}")
        if not sigs:
            return VerifyResult(signed=False, detail="the PDF has no digital signature")
        sig = next((s for s in sigs if s.field_name == FIELD_NAME), sigs[0])
        ours = self._load().signing_cert

        def check(roots: list, moment: datetime | None = None):
            context = ValidationContext(trust_roots=roots, allow_fetching=False, revocation_mode="soft-fail",
                                        moment=moment)
            ts_context = ValidationContext(trust_roots=[*roots, *self._timestamp_roots()], allow_fetching=False,
                                           revocation_mode="soft-fail")
            return validate_pdf_signature(sig, context, ts_validation_context=ts_context)

        try:
            # this deployment's certificate itself, or a root the operator added
            status = check([ours, *self._extra_roots()])
            trusted = bool(status.trusted)
            stamped = _timestamp_of(status)
            cas = self._organisation_cas()
            if not trusted and cas and status.intact and status.valid:
                # signed under the same organisation's CA (e.g. before the certificate was renewed)
                chained = check(cas)
                org = _organisation(ours)
                if chained.trusted and org is not None and _organisation(chained.signing_cert) == org:
                    status, trusted = chained, True
                    stamped = _timestamp_of(status) or stamped
            if not trusted and stamped and status.intact and status.valid:
                # a trusted time says when it was signed, so check the certificate as it stood then: a briefing
                # signed before the certificate expired still verifies afterwards
                at_signing = check([ours, *self._extra_roots(), *cas], moment=stamped)
                if at_signing.trusted:
                    status, trusted = at_signing, True
        except Exception as exc:  # noqa: BLE001
            return VerifyResult(signed=True, detail=f"signature could not be validated: {exc}")
        coverage = getattr(status.coverage, "name", str(status.coverage))
        modified = bool(getattr(status, "docmdp_ok", True) is False) or coverage != "ENTIRE_FILE"
        when = status.signer_reported_dt
        return VerifyResult(
            signed=True, intact=bool(status.intact), valid=bool(status.valid), trusted=trusted,
            covers_whole_file=coverage == "ENTIRE_FILE", modified=modified,
            signer=status.signing_cert.subject.human_friendly if status.signing_cert else None,
            signed_at=when.isoformat() if when else None,
            timestamped_at=stamped.isoformat() if stamped else None,
            detail=status.summary() if hasattr(status, "summary") else "",
        )


def _timestamp_of(status) -> datetime | None:
    """The time a trusted time-stamping authority put on the signature, if it carries one that checks out."""
    ts = getattr(status, "timestamp_validity", None)
    if ts is None or not getattr(ts, "valid", False) or not getattr(ts, "intact", False):
        return None
    if not getattr(ts, "trusted", False):
        return None
    return getattr(ts, "timestamp", None)


def _organisation(cert) -> str | None:
    """The certificate's organisation name, or None when it has none (then it can't be matched)."""
    if cert is None:
        return None
    value = cert.subject.native.get("organization_name")
    if isinstance(value, list):
        value = value[0] if value else None
    return value or None


def _write_dev_pkcs12(path: Path, password: bytes | None) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, DEV_SUBJECT),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Ibn Sina"),
    ])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
        .sign(key, hashes.SHA256())
    )
    enc = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = pkcs12.serialize_key_and_certificates(b"ibn-sina-dev", key, cert, None, enc)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.chmod(0o600)
    tmp.replace(path)
    log.warning("created a self-signed development signing certificate at %s; configure "
                "IBN_SINA_BRIEFING_SIGNING_KEY for production", path)
