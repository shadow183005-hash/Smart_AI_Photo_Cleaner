"""
Security for phone <-> PC communication.

* Encryption: the device API only runs over HTTPS (TLS). On first start the app
  creates its own certificate (data/certs). The Android app pins this exact
  certificate by its SHA-256 fingerprint, which the user compares once when
  pairing, so nobody on the Wi-Fi can impersonate the PC.
* Pairing: the dashboard shows a 6-digit code that is valid for 10 minutes,
  single use, and locked after 5 wrong attempts.
* Authentication: a paired phone receives a random 256-bit token. The database
  stores only its SHA-256 hash; every request is checked in constant time.
"""
import datetime
import hashlib
import hmac
import ipaddress
import os
import secrets
import socket

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import database

CERT_DIR = os.path.join(database.DATA_DIR, "certs")
CERT_PATH = os.path.join(CERT_DIR, "server.crt")
KEY_PATH = os.path.join(CERT_DIR, "server.key")

PAIRING_MINUTES = 10
MAX_PAIRING_ATTEMPTS = 5


def lan_ip_addresses():
    """Best guess of this PC's Wi-Fi/LAN IPv4 address(es)."""
    found = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))          # no packet is sent; picks the LAN interface
        found.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in found and not ip.startswith("127."):
                found.append(ip)
    except OSError:
        pass
    return found or ["127.0.0.1"]


def ensure_certificate():
    """Create a self-signed TLS certificate once; returns (cert_path, key_path)."""
    if os.path.exists(CERT_PATH) and os.path.exists(KEY_PATH):
        return CERT_PATH, KEY_PATH
    os.makedirs(CERT_DIR, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Smart AI Photo Cleaner")])
    alt_names = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    for ip in lan_ip_addresses():
        try:
            alt_names.append(x509.IPAddress(ipaddress.ip_address(ip)))
        except ValueError:
            pass
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True, content_commitment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    with open(KEY_PATH, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    with open(CERT_PATH, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    try:
        os.chmod(KEY_PATH, 0o600)
    except OSError:
        pass
    database.log_event("device", "Created a new TLS certificate for secure phone connections.")
    return CERT_PATH, KEY_PATH


def certificate_fingerprint():
    """SHA-256 fingerprint of the certificate, as the phone shows it (AB:CD:...)."""
    with open(CERT_PATH, "rb") as f:
        cert = x509.load_pem_x509_certificate(f.read())
    digest = cert.fingerprint(hashes.SHA256()).hex().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


# ------------------------------------------------------------------ tokens
def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_token():
    return secrets.token_urlsafe(32)


def tokens_match(token, stored_hash):
    return hmac.compare_digest(hash_token(token), stored_hash)


# ------------------------------------------------------------------ pairing codes
def create_pairing_code():
    now = datetime.datetime.now(datetime.timezone.utc)
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires = now + datetime.timedelta(minutes=PAIRING_MINUTES)
    with database.transaction() as db:
        db.execute("UPDATE pairing_codes SET used = 1 WHERE used = 0")   # only one live code at a time
        db.execute("INSERT OR REPLACE INTO pairing_codes (code, created_at, expires_at) VALUES (?, ?, ?)",
                   (code, now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")))
    return code, expires.isoformat(timespec="seconds")


def active_pairing_code():
    row = database.query_one(
        "SELECT code, expires_at FROM pairing_codes WHERE used = 0 ORDER BY created_at DESC LIMIT 1")
    if row and database.parse_iso(row["expires_at"]) > datetime.datetime.now(datetime.timezone.utc):
        return row
    return None


def consume_pairing_code(code, db):
    """Validates a code inside the caller's transaction. Returns (ok, error_message)."""
    live = db.execute("SELECT * FROM pairing_codes WHERE used = 0 ORDER BY created_at DESC LIMIT 1").fetchone()
    if not live:
        return False, "No pairing code is active. Click 'Connect Android Device' on the PC first."
    if database.parse_iso(live["expires_at"]) < datetime.datetime.now(datetime.timezone.utc):
        db.execute("UPDATE pairing_codes SET used = 1 WHERE code = ?", (live["code"],))
        return False, "The pairing code has expired. Create a new one on the PC."
    if not hmac.compare_digest(str(code), live["code"]):
        attempts = live["attempts"] + 1
        used = 1 if attempts >= MAX_PAIRING_ATTEMPTS else 0
        db.execute("UPDATE pairing_codes SET attempts = ?, used = ? WHERE code = ?", (attempts, used, live["code"]))
        if used:
            return False, "Too many wrong codes. Create a new pairing code on the PC."
        return False, "Wrong pairing code."
    db.execute("UPDATE pairing_codes SET used = 1 WHERE code = ?", (live["code"],))
    return True, None
