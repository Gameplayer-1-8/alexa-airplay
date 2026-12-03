"""Signierte Stream-URLs und kryptografische Prüfung eingehender Alexa-HTTPS-Anfragen."""
import asyncio
import base64
import hashlib
import hmac
import posixpath
import time
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse

import certifi
import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding


class StreamSigner:
    def __init__(self, secret):
        self.secret = secret.encode()

    def sign(self, session_id, expiry):
        return hmac.new(self.secret, f"{session_id}:{expiry}".encode(), hashlib.sha256).hexdigest()

    def verify(self, session_id, expiry, signature):
        return expiry >= time.time() and hmac.compare_digest(self.sign(session_id, expiry), signature)


class AlexaVerifier:
    def __init__(self):
        self.cache = {}
        self.lock = asyncio.Lock()

    @staticmethod
    def validate_url(url):
        parsed = urlparse(url)
        path = posixpath.normpath(unquote(parsed.path))
        if (parsed.scheme != "https" or parsed.hostname != "s3.amazonaws.com"
                or parsed.port not in (None, 443) or parsed.username or parsed.password
                or not path.startswith("/echo.api/") or parsed.query or parsed.fragment):
            raise ValueError("Invalid certificate URL")

    async def verify(self, headers, body, envelope, skill_id):
        if not skill_id:
            raise ValueError("Skill ID not configured")
        application = envelope.get("context", {}).get("System", {}).get("application", {})
        if application.get("applicationId") != skill_id:
            raise ValueError("Wrong skill ID")
        stamp = datetime.fromisoformat(envelope["request"]["timestamp"].replace("Z", "+00:00"))
        if stamp.tzinfo is None or abs((datetime.now(timezone.utc) - stamp).total_seconds()) > 150:
            raise ValueError("Expired Alexa request")
        url = headers.get("signaturecertchainurl", "")
        self.validate_url(url)
        signature = base64.b64decode(headers.get("signature-256", ""), validate=True)
        if not signature:
            raise ValueError("Missing signature")
        async with self.lock:
            cached = self.cache.get(url)
            if not cached or cached[0] < time.time():
                async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
                    async with client.stream("GET", url) as response:
                        response.raise_for_status()
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            data.extend(chunk)
                            if len(data) > 65536:
                                raise ValueError("Certificate chain too large")
                certs = x509.load_pem_x509_certificates(bytes(data))
                if not certs:
                    raise ValueError("No certificates")
                await asyncio.to_thread(self.verify_chain, certs)
                leaf = certs[0]
                if len(self.cache) >= 16:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[url] = (min(time.time() + 3600, leaf.not_valid_after_utc.timestamp()), leaf)
            leaf = self.cache[url][1]
        if not leaf.not_valid_before_utc <= datetime.now(timezone.utc) <= leaf.not_valid_after_utc:
            raise ValueError("Certificate expired")
        leaf.public_key().verify(signature, body, padding.PKCS1v15(), hashes.SHA256())

    @staticmethod
    def verify_chain(certs):
        # OpenSSL prüft den Zertifikatspfad gegen den öffentlichen Truststore.
        from OpenSSL import crypto
        trust = crypto.X509Store()
        trust.load_locations(certifi.where())
        chain = [crypto.X509.from_cryptography(cert) for cert in certs]
        crypto.X509StoreContext(trust, chain[0], chain[1:]).verify_certificate()
        names = certs[0].extensions.get_extension_for_class(x509.SubjectAlternativeName)
        if "echo-api.amazon.com" not in names.value.get_values_for_type(x509.DNSName):
            raise ValueError("Signing certificate is not for Alexa")
