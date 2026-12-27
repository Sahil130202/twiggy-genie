"""Authenticated streaming AES-256-GCM encryption/verification/decryption/rekey for DB backups (F-24, O-5).

Supported Formats:
1. `TWIGGYGCM2` (current default — O-5):
   - Header:
     - MAGIC:       10 bytes (`b"TWIGGYGCM2"`)
     - KEY_ID_LEN:   2 bytes big-endian uint16 (1..128)
     - KEY_ID:      `KEY_ID_LEN` UTF-8 bytes matching `[A-Za-z0-9._:-]+`
     - SALT:        16 bytes (random per archive, PBKDF2-HMAC-SHA256 600,000 iterations)
     - BASE_NONCE:  12 bytes (random per archive; chunk `i` XORs uint32 counter into last 4 bytes)
     - CHUNK_SIZE:   4 bytes big-endian uint32 (default 65,536 bytes)
   - Sequence of authenticated chunks until final chunk (`is_final == 1`):
     - FLAGS:        1 byte (`0` = intermediate chunk, `1` = final chunk)
     - CT_LEN:       4 bytes big-endian uint32 (ciphertext + 16-byte GCM tag)
     - CIPHERTEXT:   `CT_LEN` bytes encrypted with AES-256-GCM using AAD =
                     `FULL_HEADER_BYTES || chunk_index (uint64 BE) || is_final (uint8)`
   - Binding `FULL_HEADER_BYTES` into every chunk's AAD cryptographically authenticates
     `key_id`, `salt`, `base_nonce`, and `chunk_size`: tampering any header byte fails GCM.

2. `TWIGGYGCM1` (legacy read/verify/decrypt/rekey compatibility):
   - Header (42 bytes): `MAGIC (10) || SALT (16) || BASE_NONCE (12) || CHUNK_SIZE (4)`
   - Chunk AAD: `MAGIC || chunk_index (uint64 BE) || is_final (uint8)`

Security properties:
- Authenticated encryption (AES-256-GCM): any bit flip, `key_id` tampering, chunk
  reordering, chunk substitution, truncation, or trailing garbage fails authentication.
- Streaming I/O: supports piping directly from `pg_dump` and into `pg_restore`, and
  streaming chunk-by-chunk `rekey` without EVER writing plaintext dumps to disk.
- Keys are read exclusively from environment variables (`BACKUP_ENCRYPTION_KEY`,
  `BACKUP_KEYRING_JSON`, `BACKUP_OLD_ENCRYPTION_KEY`, `BACKUP_NEW_ENCRYPTION_KEY`),
  never passed on the command line (avoids `ps` exposure).
"""

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import sys
from typing import BinaryIO, Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

MAGIC_V1 = b"TWIGGYGCM1"
MAGIC_V2 = b"TWIGGYGCM2"
MAGIC = MAGIC_V1  # Backward-compatible export for existing imports/tests.

MANIFEST_VERSION = "TWIGGYMANIFEST1"
MANIFEST_MAC_ALG = "HMAC-SHA256"
MANIFEST_KDF_DOMAIN = b"TWIGGYMANIFEST1\x00"
MANIFEST_HKDF_INFO = b"twiggy-backup-manifest-hmac-v1"
MANIFEST_CANONICAL_PREFIX = b"TWIGGYMANIFEST1\n"
MANIFEST_SIGNED_FIELDS = frozenset(
    {
        "manifest_version",
        "filename",
        "sha256",
        "size_bytes",
        "format",
        "key_id",
        "plaintext_bytes",
        "uploaded_at",
        "mac_alg",
        "mac_salt",
    }
)
_UNSET = object()

SALT_LEN = 16
NONCE_LEN = 12
PBKDF2_ITERATIONS = 600_000
DEFAULT_CHUNK_SIZE = 65_536
MIN_PASSPHRASE_LENGTH = 16
MAX_KEY_ID_LEN = 128

_KEY_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ARCHIVE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.dump\.gcm$")

_HEADER_V1_BODY_STRUCT = struct.Struct(f"!{SALT_LEN}s{NONCE_LEN}sI")
_HEADER_V2_KEYLEN_STRUCT = struct.Struct("!H")
_CHUNK_HEADER_STRUCT = struct.Struct("!BI")
_AAD_V1_STRUCT = struct.Struct(f"!{len(MAGIC_V1)}sQB")
_AAD_TRAILER_STRUCT = struct.Struct("!QB")


class BackupCryptoError(Exception):
    """Raised when backup authentication, format validation, or key validation fails."""


@dataclass(frozen=True)
class BackupHeaderMetadata:
    """Parsed header metadata for TWIGGYGCM1 or TWIGGYGCM2 archives."""

    format: str
    version: int
    key_id: str | None
    chunk_size: int
    header_bytes: bytes
    salt: bytes
    base_nonce: bytes

    def public_dict(self) -> dict[str, object]:
        return {
            "format": self.format,
            "version": self.version,
            "key_id": self.key_id,
            "chunk_size": self.chunk_size,
            "header_size_bytes": len(self.header_bytes),
        }


def validate_key_id(key_id: str) -> str:
    """Validate authenticated key_id identifier for TWIGGYGCM2 headers."""
    cleaned = key_id.strip()
    if not cleaned or not _KEY_ID_RE.match(cleaned):
        raise BackupCryptoError(
            "key_id must be 1-128 characters matching [A-Za-z0-9._:-]."
        )
    return cleaned


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    cleaned = passphrase.strip()
    if len(cleaned) < MIN_PASSPHRASE_LENGTH:
        raise BackupCryptoError(
            f"BACKUP_ENCRYPTION_KEY must be at least {MIN_PASSPHRASE_LENGTH} characters."
        )
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    return kdf.derive(cleaned.encode("utf-8"))


def _derive_manifest_mac_key(passphrase: str, salt: bytes) -> bytes:
    """Derive a dedicated HMAC-SHA256 manifest authentication key domain-separated from AES-GCM keys.

    Uses a domain-prefixed PBKDF2 salt (`TWIGGYMANIFEST1\\x00 || salt`) followed by HKDF-SHA256
    with info `twiggy-backup-manifest-hmac-v1` so manifest MAC keys can never collide with or
    reuse archive AES-256-GCM encryption keys or nonces.
    """
    if len(salt) != SALT_LEN:
        raise BackupCryptoError("Invalid manifest salt length.")
    master_key = _derive_key(passphrase, MANIFEST_KDF_DOMAIN + salt)
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=MANIFEST_HKDF_INFO,
    )
    return hkdf.derive(master_key)


def _select_passphrase_for_key_id(
    key_id: str | None,
    passphrase: str | None,
    keyring: dict[str, str] | None,
) -> str:
    """Resolve passphrase for a manifest or archive `key_id` using keyring and/or primary key."""
    if key_id is not None:
        if keyring and key_id in keyring:
            return keyring[key_id]
        if passphrase is not None and passphrase.strip():
            return passphrase
        if keyring is not None:
            raise BackupCryptoError(
                f"No passphrase found in keyring for key_id={key_id!r}."
            )
        raise BackupCryptoError("No backup encryption key provided.")

    if passphrase is not None and passphrase.strip():
        return passphrase
    if keyring and "default" in keyring:
        return keyring["default"]
    raise BackupCryptoError("No backup encryption key provided.")


def _validate_manifest_uploaded_at(raw_ts: object) -> datetime:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise BackupCryptoError("Backup manifest uploaded_at must be a non-empty ISO-8601 string.")
    try:
        parsed = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise BackupCryptoError("Backup manifest uploaded_at is not valid ISO-8601.") from exc
    if parsed.tzinfo is None:
        raise BackupCryptoError("Backup manifest uploaded_at must include timezone offset (UTC).")
    return parsed.astimezone(timezone.utc)


def _validate_manifest_filename(filename: object) -> str:
    if (
        not isinstance(filename, str)
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or not _SAFE_ARCHIVE_FILENAME_RE.match(filename)
    ):
        raise BackupCryptoError(f"Invalid archive filename in backup manifest: {filename!r}.")
    return filename


def _canonical_manifest_bytes(signed_payload: Mapping[str, object]) -> bytes:
    """Deterministic canonical UTF-8 JSON representation for manifest HMAC calculation."""
    canonical = json.dumps(
        dict(signed_payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return MANIFEST_CANONICAL_PREFIX + canonical


def sign_backup_manifest(
    *,
    filename: str,
    sha256: str,
    size_bytes: int,
    format: str,
    key_id: str | None,
    plaintext_bytes: int,
    uploaded_at: str,
    passphrase: str | None = None,
    keyring: dict[str, str] | None = None,
) -> dict[str, object]:
    """Create a canonically serialized, HMAC-SHA256 authenticated `TWIGGYMANIFEST1` manifest."""
    validated_filename = _validate_manifest_filename(filename)
    if not isinstance(sha256, str) or not _HEX_64_RE.match(sha256):
        raise BackupCryptoError("Backup manifest sha256 must be a 64-character lowercase hex string.")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes <= 0:
        raise BackupCryptoError("Backup manifest size_bytes must be a positive integer.")
    if isinstance(plaintext_bytes, bool) or not isinstance(plaintext_bytes, int) or plaintext_bytes < 0:
        raise BackupCryptoError("Backup manifest plaintext_bytes must be a non-negative integer.")
    if format not in ("TWIGGYGCM1", "TWIGGYGCM2"):
        raise BackupCryptoError(f"Unsupported backup format for manifest: {format!r}.")
    if format == "TWIGGYGCM2":
        if not isinstance(key_id, str):
            raise BackupCryptoError("TWIGGYGCM2 manifest requires a non-empty key_id.")
        validated_key_id: str | None = validate_key_id(key_id)
    else:
        validated_key_id = validate_key_id(key_id) if isinstance(key_id, str) else None
    _validate_manifest_uploaded_at(uploaded_at)

    resolved_passphrase = _select_passphrase_for_key_id(
        validated_key_id, passphrase, keyring
    )
    salt = secrets.token_bytes(SALT_LEN)
    signed_payload: dict[str, object] = {
        "manifest_version": MANIFEST_VERSION,
        "filename": validated_filename,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "format": format,
        "key_id": validated_key_id,
        "plaintext_bytes": plaintext_bytes,
        "uploaded_at": uploaded_at,
        "mac_alg": MANIFEST_MAC_ALG,
        "mac_salt": salt.hex(),
    }
    mac_key = _derive_manifest_mac_key(resolved_passphrase, salt)
    mac_hex = hmac.new(
        mac_key, _canonical_manifest_bytes(signed_payload), hashlib.sha256
    ).hexdigest()
    return {**signed_payload, "mac": mac_hex}


def verify_backup_manifest(
    manifest: object,
    *,
    passphrase: str | None = None,
    keyring: dict[str, str] | None = None,
    expected_filename: str | None = None,
    expected_sha256: str | None = None,
    expected_size_bytes: int | None = None,
    expected_format: str | None = None,
    expected_key_id: object = _UNSET,
    expected_plaintext_bytes: int | None = None,
) -> dict[str, object]:
    """Cryptographically verify a `TWIGGYMANIFEST1` manifest and bind it to archive metadata.

    Rejects unauthenticated legacy manifests, extra/missing fields, invalid types,
    wrong/unknown keys, tampered metadata (including `uploaded_at`, `filename`, `sha256`,
    `size_bytes`, `key_id`, `format`, `plaintext_bytes`, `manifest_version`, `mac`),
    and manifests copied onto a different archive object.
    """
    if not isinstance(manifest, dict):
        raise BackupCryptoError("Backup manifest must be a JSON object.")

    expected_keys = MANIFEST_SIGNED_FIELDS | {"mac"}
    actual_keys = set(manifest.keys())
    if actual_keys != expected_keys:
        missing = sorted(expected_keys - actual_keys)
        extra = sorted(actual_keys - expected_keys)
        raise BackupCryptoError(
            f"Unauthenticated or malformed backup manifest (missing={missing}, extra={extra})."
        )

    if manifest.get("manifest_version") != MANIFEST_VERSION:
        raise BackupCryptoError(
            f"Unsupported or unauthenticated manifest_version={manifest.get('manifest_version')!r} "
            f"(expected {MANIFEST_VERSION!r})."
        )
    if manifest.get("mac_alg") != MANIFEST_MAC_ALG:
        raise BackupCryptoError(
            f"Unsupported manifest mac_alg={manifest.get('mac_alg')!r}."
        )

    mac_salt_hex = manifest.get("mac_salt")
    provided_mac = manifest.get("mac")
    if not isinstance(mac_salt_hex, str) or not _HEX_32_RE.match(mac_salt_hex):
        raise BackupCryptoError("Backup manifest mac_salt must be 32 lowercase hex chars.")
    if not isinstance(provided_mac, str) or not _HEX_64_RE.match(provided_mac):
        raise BackupCryptoError("Backup manifest mac must be 64 lowercase hex chars.")

    filename = _validate_manifest_filename(manifest.get("filename"))
    sha256_val = manifest.get("sha256")
    if not isinstance(sha256_val, str) or not _HEX_64_RE.match(sha256_val):
        raise BackupCryptoError("Backup manifest sha256 must be 64 lowercase hex chars.")

    size_bytes = manifest.get("size_bytes")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes <= 0:
        raise BackupCryptoError("Backup manifest size_bytes must be a positive integer.")

    plaintext_bytes = manifest.get("plaintext_bytes")
    if (
        isinstance(plaintext_bytes, bool)
        or not isinstance(plaintext_bytes, int)
        or plaintext_bytes < 0
    ):
        raise BackupCryptoError("Backup manifest plaintext_bytes must be a non-negative integer.")

    fmt = manifest.get("format")
    if fmt not in ("TWIGGYGCM1", "TWIGGYGCM2"):
        raise BackupCryptoError(f"Invalid backup manifest format={fmt!r}.")

    key_id = manifest.get("key_id")
    if fmt == "TWIGGYGCM2":
        if not isinstance(key_id, str):
            raise BackupCryptoError("TWIGGYGCM2 backup manifest requires string key_id.")
        key_id = validate_key_id(key_id)
    elif key_id is not None:
        if not isinstance(key_id, str):
            raise BackupCryptoError("Invalid key_id type in backup manifest.")
        key_id = validate_key_id(key_id)

    _validate_manifest_uploaded_at(manifest.get("uploaded_at"))

    resolved_passphrase = _select_passphrase_for_key_id(key_id, passphrase, keyring)
    salt = bytes.fromhex(mac_salt_hex)
    signed_payload = {k: manifest[k] for k in MANIFEST_SIGNED_FIELDS}
    mac_key = _derive_manifest_mac_key(resolved_passphrase, salt)
    expected_mac = hmac.new(
        mac_key, _canonical_manifest_bytes(signed_payload), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_mac.encode("ascii"), provided_mac.encode("ascii")):
        raise BackupCryptoError(
            "Backup manifest HMAC-SHA256 authentication failed: wrong key or tampered metadata."
        )

    # Bind verified manifest strictly to archive object name and verified archive properties.
    if expected_filename is not None and filename != expected_filename:
        raise BackupCryptoError(
            f"Backup manifest filename mismatch: manifest={filename!r}, object={expected_filename!r}."
        )
    if expected_sha256 is not None and sha256_val != expected_sha256:
        raise BackupCryptoError(
            f"Backup manifest sha256 mismatch: manifest={sha256_val}, archive={expected_sha256}."
        )
    if expected_size_bytes is not None and size_bytes != expected_size_bytes:
        raise BackupCryptoError(
            f"Backup manifest size_bytes mismatch: manifest={size_bytes}, archive={expected_size_bytes}."
        )
    if expected_format is not None and fmt != expected_format:
        raise BackupCryptoError(
            f"Backup manifest format mismatch: manifest={fmt!r}, archive={expected_format!r}."
        )
    if expected_key_id is not _UNSET and key_id != expected_key_id:
        raise BackupCryptoError(
            f"Backup manifest key_id mismatch: manifest={key_id!r}, archive={expected_key_id!r}."
        )
    if expected_plaintext_bytes is not None and plaintext_bytes != expected_plaintext_bytes:
        raise BackupCryptoError(
            f"Backup manifest plaintext_bytes mismatch: manifest={plaintext_bytes}, archive={expected_plaintext_bytes}."
        )

    return dict(manifest)


def _chunk_nonce(base_nonce: bytes, chunk_index: int) -> bytes:
    if chunk_index >= (1 << 32):
        raise BackupCryptoError("Archive exceeds maximum chunk count.")
    prefix = base_nonce[:8]
    tail_int = struct.unpack("!I", base_nonce[8:])[0] ^ chunk_index
    return prefix + struct.pack("!I", tail_int)


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        part = stream.read(n - len(buf))
        if not part:
            break
        buf.extend(part)
    return bytes(buf)


def _build_header_v1(salt: bytes, base_nonce: bytes, chunk_size: int) -> bytes:
    return MAGIC_V1 + _HEADER_V1_BODY_STRUCT.pack(salt, base_nonce, chunk_size)


def _build_header_v2(
    key_id: str,
    salt: bytes,
    base_nonce: bytes,
    chunk_size: int,
) -> bytes:
    validated_key_id = validate_key_id(key_id)
    key_id_bytes = validated_key_id.encode("utf-8")
    return (
        MAGIC_V2
        + _HEADER_V2_KEYLEN_STRUCT.pack(len(key_id_bytes))
        + key_id_bytes
        + _HEADER_V1_BODY_STRUCT.pack(salt, base_nonce, chunk_size)
    )


def _chunk_aad(meta: BackupHeaderMetadata, chunk_index: int, is_final: int) -> bytes:
    if meta.version == 1:
        return _AAD_V1_STRUCT.pack(MAGIC_V1, chunk_index, is_final)
    return meta.header_bytes + _AAD_TRAILER_STRUCT.pack(chunk_index, is_final)


def inspect_stream(in_stream: BinaryIO) -> BackupHeaderMetadata:
    """Read and validate a TWIGGYGCM1 or TWIGGYGCM2 header without requiring keys."""
    magic = _read_exact(in_stream, len(MAGIC_V1))
    if len(magic) != len(MAGIC_V1):
        raise BackupCryptoError("Truncated or invalid encrypted backup header.")

    if magic == MAGIC_V1:
        body = _read_exact(in_stream, _HEADER_V1_BODY_STRUCT.size)
        if len(body) != _HEADER_V1_BODY_STRUCT.size:
            raise BackupCryptoError("Truncated TWIGGYGCM1 header.")
        salt, base_nonce, chunk_size = _HEADER_V1_BODY_STRUCT.unpack(body)
        if chunk_size < 1024 or chunk_size > 16 * 1024 * 1024:
            raise BackupCryptoError("Invalid chunk size in backup header.")
        return BackupHeaderMetadata(
            format="TWIGGYGCM1",
            version=1,
            key_id=None,
            chunk_size=chunk_size,
            header_bytes=magic + body,
            salt=salt,
            base_nonce=base_nonce,
        )

    if magic == MAGIC_V2:
        key_len_raw = _read_exact(in_stream, _HEADER_V2_KEYLEN_STRUCT.size)
        if len(key_len_raw) != _HEADER_V2_KEYLEN_STRUCT.size:
            raise BackupCryptoError("Truncated TWIGGYGCM2 key_id length.")
        (key_id_len,) = _HEADER_V2_KEYLEN_STRUCT.unpack(key_len_raw)
        if key_id_len < 1 or key_id_len > MAX_KEY_ID_LEN:
            raise BackupCryptoError("Invalid TWIGGYGCM2 key_id length.")
        key_id_raw = _read_exact(in_stream, key_id_len)
        if len(key_id_raw) != key_id_len:
            raise BackupCryptoError("Truncated TWIGGYGCM2 key_id bytes.")
        try:
            key_id = validate_key_id(key_id_raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise BackupCryptoError("Invalid UTF-8 in TWIGGYGCM2 key_id.") from exc

        body = _read_exact(in_stream, _HEADER_V1_BODY_STRUCT.size)
        if len(body) != _HEADER_V1_BODY_STRUCT.size:
            raise BackupCryptoError("Truncated TWIGGYGCM2 header body.")
        salt, base_nonce, chunk_size = _HEADER_V1_BODY_STRUCT.unpack(body)
        if chunk_size < 1024 or chunk_size > 16 * 1024 * 1024:
            raise BackupCryptoError("Invalid chunk size in backup header.")
        return BackupHeaderMetadata(
            format="TWIGGYGCM2",
            version=2,
            key_id=key_id,
            chunk_size=chunk_size,
            header_bytes=magic + key_len_raw + key_id_raw + body,
            salt=salt,
            base_nonce=base_nonce,
        )

    raise BackupCryptoError(
        "Unrecognized backup magic header (expected TWIGGYGCM1 or TWIGGYGCM2)."
    )


def encrypt_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    passphrase: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    key_id: str | None = "default",
    format_version: int = 2,
) -> int:
    """Encrypt `in_stream` into `out_stream` using chunked AES-256-GCM. Returns plaintext bytes."""
    if chunk_size < 1024 or chunk_size > 16 * 1024 * 1024:
        raise BackupCryptoError("chunk_size must be between 1 KiB and 16 MiB.")
    if format_version not in (1, 2):
        raise BackupCryptoError("format_version must be 1 or 2.")

    salt = secrets.token_bytes(SALT_LEN)
    base_nonce = secrets.token_bytes(NONCE_LEN)
    key = _derive_key(passphrase, salt)
    aesgcm = AESGCM(key)

    if format_version == 1:
        header_bytes = _build_header_v1(salt, base_nonce, chunk_size)
        meta = BackupHeaderMetadata(
            format="TWIGGYGCM1",
            version=1,
            key_id=None,
            chunk_size=chunk_size,
            header_bytes=header_bytes,
            salt=salt,
            base_nonce=base_nonce,
        )
    else:
        resolved_key_id = validate_key_id(key_id or "default")
        header_bytes = _build_header_v2(resolved_key_id, salt, base_nonce, chunk_size)
        meta = BackupHeaderMetadata(
            format="TWIGGYGCM2",
            version=2,
            key_id=resolved_key_id,
            chunk_size=chunk_size,
            header_bytes=header_bytes,
            salt=salt,
            base_nonce=base_nonce,
        )

    out_stream.write(header_bytes)

    chunk_index = 0
    total_plaintext = 0
    current = _read_exact(in_stream, chunk_size)

    while True:
        next_chunk = _read_exact(in_stream, chunk_size) if current else b""
        is_final = 1 if not next_chunk else 0
        aad = _chunk_aad(meta, chunk_index, is_final)
        nonce = _chunk_nonce(base_nonce, chunk_index)
        ct = aesgcm.encrypt(nonce, current, aad)
        out_stream.write(_CHUNK_HEADER_STRUCT.pack(is_final, len(ct)))
        out_stream.write(ct)
        total_plaintext += len(current)

        if is_final == 1:
            break
        current = next_chunk
        chunk_index += 1

    out_stream.flush()
    return total_plaintext


def _select_passphrase_for_header(
    meta: BackupHeaderMetadata,
    passphrase: str | None,
    keyring: dict[str, str] | None,
) -> str:
    if meta.key_id is not None and keyring and meta.key_id in keyring:
        return keyring[meta.key_id]
    if passphrase is not None and passphrase.strip():
        return passphrase
    if meta.key_id is not None and keyring:
        raise BackupCryptoError(
            f"No passphrase found in keyring for backup key_id={meta.key_id!r}."
        )
    raise BackupCryptoError("No backup encryption key provided.")


def decrypt_or_verify_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO | None,
    passphrase: str | None = None,
    *,
    keyring: dict[str, str] | None = None,
) -> int:
    """Authenticate every AES-256-GCM chunk (TWIGGYGCM1 or TWIGGYGCM2) and optionally write plaintext."""
    meta, plaintext_bytes = decrypt_or_verify_stream_with_meta(
        in_stream,
        out_stream,
        passphrase,
        keyring=keyring,
    )
    _ = meta
    return plaintext_bytes


def decrypt_or_verify_stream_with_meta(
    in_stream: BinaryIO,
    out_stream: BinaryIO | None,
    passphrase: str | None = None,
    *,
    keyring: dict[str, str] | None = None,
) -> tuple[BackupHeaderMetadata, int]:
    """Authenticate every chunk and return `(header_metadata, plaintext_bytes)`."""
    meta = inspect_stream(in_stream)
    resolved_passphrase = _select_passphrase_for_header(meta, passphrase, keyring)
    key = _derive_key(resolved_passphrase, meta.salt)
    aesgcm = AESGCM(key)

    chunk_index = 0
    total_plaintext = 0
    saw_final = False

    while True:
        chunk_hdr = _read_exact(in_stream, _CHUNK_HEADER_STRUCT.size)
        if not chunk_hdr:
            if not saw_final:
                raise BackupCryptoError("Encrypted backup is truncated (missing final chunk).")
            break
        if saw_final:
            raise BackupCryptoError("Unexpected trailing data after final authenticated chunk.")
        if len(chunk_hdr) != _CHUNK_HEADER_STRUCT.size:
            raise BackupCryptoError("Truncated chunk header in encrypted backup.")

        is_final, ct_len = _CHUNK_HEADER_STRUCT.unpack(chunk_hdr)
        if is_final not in (0, 1):
            raise BackupCryptoError("Invalid chunk flag byte.")
        if ct_len < 16 or ct_len > meta.chunk_size + 16:
            raise BackupCryptoError("Invalid ciphertext length in encrypted backup.")

        ct = _read_exact(in_stream, ct_len)
        if len(ct) != ct_len:
            raise BackupCryptoError("Truncated ciphertext chunk in encrypted backup.")

        aad = _chunk_aad(meta, chunk_index, is_final)
        nonce = _chunk_nonce(meta.base_nonce, chunk_index)
        try:
            plaintext = aesgcm.decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            raise BackupCryptoError(
                f"AES-256-GCM authentication failed at chunk {chunk_index}: "
                "wrong key or tampered/corrupted backup."
            ) from exc

        if out_stream is not None and plaintext:
            out_stream.write(plaintext)
        total_plaintext += len(plaintext)

        if is_final == 1:
            saw_final = True
        chunk_index += 1

    if out_stream is not None:
        out_stream.flush()
    return meta, total_plaintext


def rekey_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    *,
    old_passphrase: str | None = None,
    new_passphrase: str,
    new_key_id: str,
    keyring: dict[str, str] | None = None,
) -> dict[str, object]:
    """Stream-rekey a TWIGGYGCM1 or TWIGGYGCM2 archive directly into a new TWIGGYGCM2 archive.

    Decrypts chunk-by-chunk in memory and immediately re-encrypts each chunk under a
    fresh salt, fresh base nonce, and authenticated `new_key_id` — NEVER writes plaintext to disk.
    """
    old_meta = inspect_stream(in_stream)
    resolved_old_pass = _select_passphrase_for_header(old_meta, old_passphrase, keyring)
    old_key = _derive_key(resolved_old_pass, old_meta.salt)
    old_aes = AESGCM(old_key)

    validated_new_key_id = validate_key_id(new_key_id)
    new_salt = secrets.token_bytes(SALT_LEN)
    new_base_nonce = secrets.token_bytes(NONCE_LEN)
    new_key = _derive_key(new_passphrase, new_salt)
    new_aes = AESGCM(new_key)

    new_header = _build_header_v2(
        validated_new_key_id,
        new_salt,
        new_base_nonce,
        old_meta.chunk_size,
    )
    new_meta = BackupHeaderMetadata(
        format="TWIGGYGCM2",
        version=2,
        key_id=validated_new_key_id,
        chunk_size=old_meta.chunk_size,
        header_bytes=new_header,
        salt=new_salt,
        base_nonce=new_base_nonce,
    )
    out_stream.write(new_header)

    chunk_index = 0
    total_plaintext = 0
    saw_final = False

    while True:
        chunk_hdr = _read_exact(in_stream, _CHUNK_HEADER_STRUCT.size)
        if not chunk_hdr:
            if not saw_final:
                raise BackupCryptoError("Encrypted backup is truncated (missing final chunk).")
            break
        if saw_final:
            raise BackupCryptoError("Unexpected trailing data after final authenticated chunk.")
        if len(chunk_hdr) != _CHUNK_HEADER_STRUCT.size:
            raise BackupCryptoError("Truncated chunk header in encrypted backup.")

        is_final, ct_len = _CHUNK_HEADER_STRUCT.unpack(chunk_hdr)
        if is_final not in (0, 1):
            raise BackupCryptoError("Invalid chunk flag byte.")
        if ct_len < 16 or ct_len > old_meta.chunk_size + 16:
            raise BackupCryptoError("Invalid ciphertext length in encrypted backup.")

        ct = _read_exact(in_stream, ct_len)
        if len(ct) != ct_len:
            raise BackupCryptoError("Truncated ciphertext chunk in encrypted backup.")

        old_aad = _chunk_aad(old_meta, chunk_index, is_final)
        old_nonce = _chunk_nonce(old_meta.base_nonce, chunk_index)
        try:
            plaintext = old_aes.decrypt(old_nonce, ct, old_aad)
        except InvalidTag as exc:
            raise BackupCryptoError(
                f"AES-256-GCM authentication failed at chunk {chunk_index} during rekey."
            ) from exc

        new_aad = _chunk_aad(new_meta, chunk_index, is_final)
        new_nonce = _chunk_nonce(new_base_nonce, chunk_index)
        new_ct = new_aes.encrypt(new_nonce, plaintext, new_aad)
        out_stream.write(_CHUNK_HEADER_STRUCT.pack(is_final, len(new_ct)))
        out_stream.write(new_ct)
        total_plaintext += len(plaintext)

        if is_final == 1:
            saw_final = True
        chunk_index += 1

    out_stream.flush()
    return {
        "source_format": old_meta.format,
        "source_key_id": old_meta.key_id,
        "target_format": "TWIGGYGCM2",
        "target_key_id": validated_new_key_id,
        "plaintext_bytes": total_plaintext,
        "chunks_rekeyed": chunk_index,
    }


def sha256_file(path: str) -> str:
    """Return hex SHA-256 digest of a file streamed in 64 KiB blocks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _load_keyring_from_env(env_var: str = "BACKUP_KEYRING_JSON") -> dict[str, str] | None:
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BackupCryptoError(f"{env_var} is not valid JSON.") from exc
    if not isinstance(parsed, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in parsed.items()
    ):
        raise BackupCryptoError(f"{env_var} must be a JSON object mapping key_id -> passphrase.")
    return parsed


def _resolve_passphrase(env_var: str, *, required: bool = True) -> str | None:
    val = os.environ.get(env_var, "")
    if not val.strip():
        if required:
            raise BackupCryptoError(f"Required environment variable {env_var} is not set.")
        return None
    return val


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Authenticated AES-256-GCM streaming backup crypto utility (TWIGGYGCM2 + TWIGGYGCM1)."
    )
    parser.add_argument(
        "action",
        choices=("encrypt", "inspect", "verify", "decrypt", "rekey"),
    )
    parser.add_argument("--input", "-i", type=str, default="-", help="Input path or '-' for stdin.")
    parser.add_argument("--output", "-o", type=str, default="-", help="Output path or '-' for stdout.")
    parser.add_argument(
        "--key-env",
        type=str,
        default="BACKUP_ENCRYPTION_KEY",
        help="Environment variable containing the primary backup passphrase.",
    )
    parser.add_argument(
        "--keyring-env",
        type=str,
        default="BACKUP_KEYRING_JSON",
        help="Optional environment variable containing JSON {key_id: passphrase} keyring.",
    )
    parser.add_argument(
        "--key-id",
        type=str,
        default=os.environ.get("BACKUP_KEY_ID", "default"),
        help="Authenticated key_id embedded in TWIGGYGCM2 headers (encrypt).",
    )
    parser.add_argument(
        "--format",
        choices=("v1", "v2"),
        default="v2",
        help="Encryption archive format version (default: v2 / TWIGGYGCM2).",
    )
    parser.add_argument(
        "--old-key-env",
        type=str,
        default="BACKUP_OLD_ENCRYPTION_KEY",
        help="Environment variable for source passphrase during rekey.",
    )
    parser.add_argument(
        "--new-key-env",
        type=str,
        default="BACKUP_NEW_ENCRYPTION_KEY",
        help="Environment variable for target passphrase during rekey.",
    )
    parser.add_argument(
        "--new-key-id",
        type=str,
        default=os.environ.get("BACKUP_NEW_KEY_ID", ""),
        help="Target authenticated key_id during rekey.",
    )
    args = parser.parse_args()

    try:
        if args.action == "inspect":
            in_fh = sys.stdin.buffer if args.input == "-" else open(args.input, "rb")
            try:
                meta = inspect_stream(in_fh)
            finally:
                if args.input != "-":
                    in_fh.close()
            payload = meta.public_dict()
            if args.input != "-":
                payload["file_size_bytes"] = os.path.getsize(args.input)
                payload["sha256"] = sha256_file(args.input)
            print(json.dumps(payload, sort_keys=True))
            return 0

        keyring = _load_keyring_from_env(args.keyring_env)

        if args.action == "encrypt":
            passphrase = _resolve_passphrase(args.key_env, required=False)
            if passphrase is None and keyring and args.key_id in keyring:
                passphrase = keyring[args.key_id]
            if passphrase is None:
                raise BackupCryptoError(
                    f"Required environment variable {args.key_env} is not set."
                )

            in_fh = sys.stdin.buffer if args.input == "-" else open(args.input, "rb")
            if args.output == "-":
                out_fh = sys.stdout.buffer
            else:
                fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                out_fh = os.fdopen(fd, "wb")
            try:
                encrypt_stream(
                    in_fh,
                    out_fh,
                    passphrase,
                    key_id=args.key_id,
                    format_version=1 if args.format == "v1" else 2,
                )
            finally:
                if args.input != "-":
                    in_fh.close()
                if args.output != "-":
                    out_fh.close()
            return 0

        if args.action == "verify":
            passphrase = _resolve_passphrase(args.key_env, required=(keyring is None))
            in_fh = sys.stdin.buffer if args.input == "-" else open(args.input, "rb")
            try:
                meta, verified_bytes = decrypt_or_verify_stream_with_meta(
                    in_fh,
                    None,
                    passphrase,
                    keyring=keyring,
                )
            finally:
                if args.input != "-":
                    in_fh.close()
            print(
                f"AUTHENTICATED_OK format={meta.format} key_id={meta.key_id or 'none'} "
                f"plaintext_bytes={verified_bytes}"
            )
            return 0

        if args.action == "decrypt":
            passphrase = _resolve_passphrase(args.key_env, required=(keyring is None))
            in_fh = sys.stdin.buffer if args.input == "-" else open(args.input, "rb")
            if args.output == "-":
                out_fh = sys.stdout.buffer
            else:
                fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                out_fh = os.fdopen(fd, "wb")
            try:
                decrypt_or_verify_stream(in_fh, out_fh, passphrase, keyring=keyring)
            finally:
                if args.input != "-":
                    in_fh.close()
                if args.output != "-":
                    out_fh.close()
            return 0

        # rekey (atomic output file when writing to disk, never writes plaintext)
        old_pass = _resolve_passphrase(args.old_key_env, required=False) or _resolve_passphrase(
            args.key_env, required=(keyring is None)
        )
        new_pass = _resolve_passphrase(args.new_key_env, required=True)
        assert new_pass is not None
        new_key_id = validate_key_id(args.new_key_id)

        in_fh = sys.stdin.buffer if args.input == "-" else open(args.input, "rb")
        tmp_path: str | None = None
        if args.output == "-":
            out_fh = sys.stdout.buffer
        else:
            tmp_path = f"{args.output}.rekey.tmp.{os.getpid()}"
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            out_fh = os.fdopen(fd, "wb")

        try:
            summary = rekey_stream(
                in_fh,
                out_fh,
                old_passphrase=old_pass,
                new_passphrase=new_pass,
                new_key_id=new_key_id,
                keyring=keyring,
            )
        except Exception:
            if args.output != "-":
                out_fh.close()
                if tmp_path and os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            raise
        finally:
            if args.input != "-":
                in_fh.close()

        if args.output != "-" and tmp_path is not None:
            out_fh.close()
            # Verify the freshly rekeyed archive before atomic promotion.
            with open(tmp_path, "rb") as verify_fh:
                decrypt_or_verify_stream(verify_fh, None, new_pass)
            os.replace(tmp_path, args.output)
            os.chmod(args.output, 0o600)
            summary["sha256"] = sha256_file(args.output)
            summary["output_path"] = args.output

        print(json.dumps(summary, sort_keys=True))
        return 0
    except BackupCryptoError as exc:
        print(f"BACKUP_CRYPTO_ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
