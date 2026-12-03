import base64
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from echo_bridge.security import AlexaVerifier


def certificates(domain="echo-api.amazon.com"):
    now = datetime.now(timezone.utc)
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test root")])
    root = (x509.CertificateBuilder().subject_name(root_name).issuer_name(root_name)
            .public_key(root_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now-timedelta(days=1)).not_valid_after(now+timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
            .sign(root_key, hashes.SHA256()))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)]))
            .issuer_name(root_name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now-timedelta(hours=1)).not_valid_after(now+timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), critical=False)
            .sign(root_key, hashes.SHA256()))
    return root, leaf, key


def test_certificate_chain_and_alexa_hostname_are_both_checked(tmp_path, monkeypatch):
    root, leaf, _ = certificates()
    trust = tmp_path / "root.pem"
    trust.write_bytes(root.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setattr("echo_bridge.security.certifi.where", lambda: str(trust))
    AlexaVerifier.verify_chain([leaf, root])
    other_root, other_leaf, _ = certificates()
    with pytest.raises(Exception):
        AlexaVerifier.verify_chain([other_leaf, other_root])
    root, bad_leaf, _ = certificates("attacker.example")
    trust.write_bytes(root.public_bytes(serialization.Encoding.PEM))
    with pytest.raises(ValueError, match="not for Alexa"):
        AlexaVerifier.verify_chain([bad_leaf, root])


async def test_signature_accepts_exact_body_and_rejects_tampering():
    _, leaf, key = certificates()
    verifier = AlexaVerifier()
    url = "https://s3.amazonaws.com/echo.api/test.pem"
    verifier.cache[url] = (time.time()+300, leaf)
    envelope = {"context": {"System": {"application": {"applicationId": "test-skill"}}},
                "request": {"timestamp": datetime.now(timezone.utc).isoformat()}}
    body = json.dumps(envelope).encode()
    signature = key.sign(body, padding.PKCS1v15(), hashes.SHA256())
    headers = {"signaturecertchainurl": url, "signature-256": base64.b64encode(signature).decode()}
    await verifier.verify(headers, body, envelope, "test-skill")
    with pytest.raises(Exception):
        await verifier.verify(headers, body + b" ", envelope, "test-skill")
