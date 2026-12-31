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
