"""Digital signatures for briefing PDFs (README section 9: "digitally signed for authenticity").

Each PDF is *certified* (PAdES, DocMDP "no changes"): any edit after signing shows up as a broken or
modified signature in a PDF reader and in :func:`verify`. The signer is a PKCS#12 bundle configured with
``IBN_SINA_BRIEFING_SIGNING_KEY``. Without one, a self-signed development certificate is created on first
use under the data directory, which proves integrity (the file was not changed) but not identity: a
reader will call the signer untrusted until an organisation certificate is configured.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from threading import Lock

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
    detail: str = ""

    @property
    def authentic(self) -> bool:
        """Signed by this deployment and unchanged since."""
        return self.signed and self.intact and self.valid and self.trusted and not self.modified

    def to_dict(self) -> dict:
        return {**asdict(self), "authentic": self.authentic}


class BriefingSigner:
    def __init__(self, key_path: str | Path | None, password: str | None, data_dir: str | Path) -> None:
        self.key_path = Path(key_path) if key_path else Path(data_dir) / "signing" / "dev-signer.p12"
        self.password = password.encode() if password else None
        self.self_signed = not key_path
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

    def sign(self, pdf: bytes, *, reason: str = "Machine-generated intelligence briefing",
             location: str = "Ibn Sina") -> tuple[bytes, SignatureInfo]:
        from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
        from pyhanko.sign import signers
        from pyhanko.sign.fields import MDPPerm

        signer = self._load()
        meta = signers.PdfSignatureMetadata(
            field_name=FIELD_NAME, certify=True, docmdp_permissions=MDPPerm.NO_CHANGES,
            reason=reason, location=location, name="Ibn Sina",
        )
        writer = IncrementalPdfFileWriter(BytesIO(pdf))
        out = signers.sign_pdf(writer, meta, signer=signer)
        return out.getvalue(), SignatureInfo(
            field=FIELD_NAME, signer=signer.signing_cert.subject.human_friendly,
            signed_at=datetime.now(UTC).isoformat(), certified=True, self_signed=self.self_signed,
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
        context = ValidationContext(trust_roots=[self._load().signing_cert], allow_fetching=False,
                                    revocation_mode="soft-fail")
        try:
            status = validate_pdf_signature(sig, context)
        except Exception as exc:  # noqa: BLE001
            return VerifyResult(signed=True, detail=f"signature could not be validated: {exc}")
        coverage = getattr(status.coverage, "name", str(status.coverage))
        modified = bool(getattr(status, "docmdp_ok", True) is False) or coverage != "ENTIRE_FILE"
        when = status.signer_reported_dt
        return VerifyResult(
            signed=True, intact=bool(status.intact), valid=bool(status.valid), trusted=bool(status.trusted),
            covers_whole_file=coverage == "ENTIRE_FILE", modified=modified,
            signer=status.signing_cert.subject.human_friendly if status.signing_cert else None,
            signed_at=when.isoformat() if when else None,
            detail=status.summary() if hasattr(status, "summary") else "",
        )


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
