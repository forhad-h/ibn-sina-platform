"""Briefing signatures with an organisation's certificate chain (root CA -> intermediate CA -> signer), as a
deployment would get from its PKI, instead of the self-signed development key."""

from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pypdf import PdfWriter

from ibn_sina.briefing.signing import BriefingSigner

PASSWORD = "org-pass"


def _name(cn: str, org: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, org), x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _cert(subject, issuer, key, issuer_key, *, ca: bool, days: int = 365, start_days_ago: int = 1):
    now = datetime.now(UTC)
    b = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key())
         .serial_number(x509.random_serial_number())
         .not_valid_before(now - timedelta(days=start_days_ago)).not_valid_after(now + timedelta(days=days))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False))
    if ca:
        b = b.add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                          data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                          crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
    else:
        b = (b.add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                                           data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                           crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
             .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=False))
    return b.sign(issuer_key, hashes.SHA256())


class Org:
    """An organisation's PKI: a root CA and an intermediate CA that issues signing certificates."""

    def __init__(self, org: str):
        self.org = org
        self.root_key = ec.generate_private_key(ec.SECP256R1())
        self.root = _cert(_name(f"{org} Root CA", org), _name(f"{org} Root CA", org), self.root_key,
                          self.root_key, ca=True, days=3650)
        self.int_key = ec.generate_private_key(ec.SECP256R1())
        self.intermediate = _cert(_name(f"{org} Issuing CA", org), self.root.subject, self.int_key, self.root_key,
                                  ca=True, days=1825)

    def signer_p12(self, path, cn: str, *, chain: bool = True, **kw):
        key = ec.generate_private_key(ec.SECP256R1())
        leaf = _cert(_name(cn, self.org), self.intermediate.subject, key, self.int_key, ca=False, **kw)
        cas = [self.intermediate, self.root] if chain else None
        path.write_bytes(pkcs12.serialize_key_and_certificates(
            cn.encode(), key, leaf, cas, serialization.BestAvailableEncryption(PASSWORD.encode())))
        return path


def _pdf() -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=595, height=842)
    w.add_metadata({"/Title": "Test briefing"})
    out = BytesIO()
    w.write(out)
    return out.getvalue()


@pytest.fixture
def org():
    return Org("Maritime Security Agency")


def test_organisation_chain_signs_and_verifies(org, tmp_path):
    signer = BriefingSigner(org.signer_p12(tmp_path / "s.p12", "Briefing signer 2027"), PASSWORD, tmp_path)
    pdf, info = signer.sign(_pdf())
    assert not info.self_signed and info.certified and "Briefing signer 2027" in info.signer
    result = signer.verify(pdf)
    assert result.authentic and result.covers_whole_file, result.detail
    assert "Briefing signer 2027" in result.signer
    # the intermediate travels inside the signature, so any reader that trusts the root can build the chain
    from pyhanko.pdf_utils.reader import PdfFileReader
    sig = PdfFileReader(BytesIO(pdf)).embedded_signatures[0]
    embedded = {c.subject.human_friendly for c in sig.other_embedded_certs}
    assert any("Issuing CA" in s for s in embedded), embedded
    assert not signer.verify(pdf.replace(b"/Title", b"/Titlx", 1)).authentic


def test_briefings_signed_before_a_certificate_renewal_still_verify(org, tmp_path):
    old = BriefingSigner(org.signer_p12(tmp_path / "old.p12", "Briefing signer 2026"), PASSWORD, tmp_path)
    pdf, _ = old.sign(_pdf())
    new = BriefingSigner(org.signer_p12(tmp_path / "new.p12", "Briefing signer 2027"), PASSWORD, tmp_path)
    result = new.verify(pdf)
    assert result.authentic, result.detail
    assert "Briefing signer 2026" in result.signer


def test_another_organisations_signature_is_not_trusted(org, tmp_path):
    other = Org("Someone Else")
    theirs = BriefingSigner(other.signer_p12(tmp_path / "x.p12", "Briefing signer"), PASSWORD, tmp_path)
    pdf, _ = theirs.sign(_pdf())
    ours = BriefingSigner(org.signer_p12(tmp_path / "s.p12", "Briefing signer"), PASSWORD, tmp_path)
    result = ours.verify(pdf)
    assert result.intact and result.valid and not result.trusted and not result.authentic


def test_a_bundle_without_its_chain_still_verifies_its_own_briefings(org, tmp_path):
    signer = BriefingSigner(org.signer_p12(tmp_path / "s.p12", "Briefing signer", chain=False), PASSWORD, tmp_path)
    pdf, _ = signer.sign(_pdf())
    assert signer.verify(pdf).authentic


def test_extra_trust_roots_cover_a_change_of_certificate_authority(org, tmp_path):
    old_org = Org("Maritime Security Agency (old PKI)")
    pdf, _ = BriefingSigner(old_org.signer_p12(tmp_path / "old.p12", "Old signer"), PASSWORD, tmp_path).sign(_pdf())
    roots = tmp_path / "roots.pem"
    roots.write_bytes(old_org.root.public_bytes(serialization.Encoding.PEM))
    plain = BriefingSigner(org.signer_p12(tmp_path / "s.p12", "Briefing signer"), PASSWORD, tmp_path)
    assert not plain.verify(pdf).authentic
    widened = BriefingSigner(tmp_path / "s.p12", PASSWORD, tmp_path, trust_roots=roots)
    assert widened.verify(pdf).authentic


def test_an_expired_signing_certificate_does_not_sign_silently(org, tmp_path):
    p12 = org.signer_p12(tmp_path / "s.p12", "Expired signer", days=-1, start_days_ago=30)
    signer = BriefingSigner(p12, PASSWORD, tmp_path)
    with pytest.raises(ValueError, match="expired"):
        signer.sign(_pdf())


def test_a_certificate_without_an_organisation_is_not_matched_by_name(tmp_path):
    org = Org("")  # an empty organisation name must not make every nameless signer "the same organisation"
    pdf, _ = BriefingSigner(org.signer_p12(tmp_path / "a.p12", "Signer A"), PASSWORD, tmp_path).sign(_pdf())
    other = BriefingSigner(org.signer_p12(tmp_path / "b.p12", "Signer B"), PASSWORD, tmp_path)
    assert not other.verify(pdf).authentic


def _tsa(org: Org, tmp_path, *, days: int = 3650, fixed_dt=None):
    """A time-stamping authority under the same organisation, as pyHanko's own test client uses."""
    from asn1crypto import keys as asn1_keys
    from asn1crypto import x509 as asn1_x509
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID
    from pyhanko.sign.timestamps import DummyTimeStamper
    from pyhanko_certvalidator.registry import SimpleCertificateStore

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # pyHanko's dummy TSA is RSA-only
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(_name("Time stamping authority", org.org))
            .issuer_name(org.root.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
            .sign(org.root_key, hashes.SHA256()))
    store = SimpleCertificateStore()
    store.register(asn1_x509.Certificate.load(org.root.public_bytes(serialization.Encoding.DER)))
    roots = tmp_path / "tsa-roots.pem"
    roots.write_bytes(org.root.public_bytes(serialization.Encoding.PEM))
    stamper = DummyTimeStamper(
        tsa_cert=asn1_x509.Certificate.load(cert.public_bytes(serialization.Encoding.DER)),
        tsa_key=asn1_keys.PrivateKeyInfo.load(key.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())),
        certs_to_embed=store, fixed_dt=fixed_dt)
    return stamper, roots


def test_a_timestamped_signature_carries_a_trusted_time(org, tmp_path):
    stamper, roots = _tsa(org, tmp_path)
    signer = BriefingSigner(org.signer_p12(tmp_path / "s.p12", "Briefing signer"), PASSWORD, tmp_path,
                            trust_roots=roots, timestamper=stamper)
    pdf, info = signer.sign(_pdf())
    assert info.timestamped_at, "the signature carries no trusted time"
    result = signer.verify(pdf)
    assert result.authentic and result.timestamped_at == info.timestamped_at, result.detail
    assert not signer.verify(pdf.replace(b"/Title", b"/Titlx", 1)).authentic


def test_a_timestamp_keeps_older_briefings_verifying_after_the_certificate_expires(org, tmp_path, monkeypatch):
    """A briefing signed under a certificate that has since expired, checked by the renewed install."""
    _, roots = _tsa(org, tmp_path)
    stamped_at = datetime.now(UTC) - timedelta(days=30)
    past, _ = _tsa(org, tmp_path, fixed_dt=stamped_at)
    old_p12 = org.signer_p12(tmp_path / "old.p12", "Briefing signer 2026", days=-1, start_days_ago=400)

    def sign_a_month_ago(timestamper):
        signer = BriefingSigner(old_p12, PASSWORD, tmp_path, trust_roots=roots, timestamper=timestamper)
        monkeypatch.setattr(signer, "check_validity", lambda *a, **k: None)  # it was valid when it signed
        return signer.sign(_pdf())

    stamped, info = sign_a_month_ago(past)
    assert info.timestamped_at and info.timestamped_at[:4] == str(stamped_at.year)
    plain, plain_info = sign_a_month_ago(None)
    assert plain_info.timestamped_at is None

    # the install as it stands after renewal: a new certificate from the same CA
    now = BriefingSigner(org.signer_p12(tmp_path / "new.p12", "Briefing signer 2027"), PASSWORD, tmp_path,
                         trust_roots=roots)
    assert not now.verify(plain).authentic, "an expired certificate should not verify without a trusted time"
    result = now.verify(stamped)
    assert result.authentic, result.detail
    assert result.timestamped_at == info.timestamped_at


def test_verify_briefing_command_checks_a_pdf(org, tmp_path, monkeypatch, capsys):
    """An operator can check a briefing from the command line."""
    import json

    from ibn_sina.cli import main

    p12 = org.signer_p12(tmp_path / "s.p12", "Briefing signer")
    monkeypatch.setenv("IBN_SINA_BRIEFING_SIGNING_KEY", str(p12))
    monkeypatch.setenv("IBN_SINA_BRIEFING_SIGNING_PASSWORD", PASSWORD)
    monkeypatch.setenv("IBN_SINA_DATA_DIR", str(tmp_path))
    pdf, _ = BriefingSigner(p12, PASSWORD, tmp_path).sign(_pdf())
    signed = tmp_path / "briefing.pdf"
    signed.write_bytes(pdf)

    assert main(["verify-briefing", str(signed)]) == 0
    assert json.loads(capsys.readouterr().out)["authentic"] is True

    signed.write_bytes(pdf.replace(b"/Title", b"/Titlx", 1))
    assert main(["verify-briefing", str(signed)]) == 1
    assert json.loads(capsys.readouterr().out)["authentic"] is False
