"""Authenticated streaming AES-256-GCM encryption/verification/decryption for DB backups (F-24).

Format (`TWIGGYGCM1`):
- Header (42 bytes):
  - MAGIC:       10 bytes (`b"TWIGGYGCM1"`)
  - SALT:        16 bytes (random per archive, PBKDF2-HMAC-SHA256 600,000 iterations)
  - BASE_NONCE:  12 bytes (random per archive; chunk `i` XORs uint32 counter into last 4 bytes)
  - CHUNK_SIZE:   4 bytes big-endian uint32 (default 65,536 bytes)
- Sequence of authenticated chunks until final chunk (`is_final == 1`):
  - FLAGS:        1 byte (`0` = intermediate chunk, `1` = final chunk)
  - CT_LEN:       4 bytes big-endian uint32 (ciphertext + 16-byte GCM tag)
  - CIPHERTEXT:   `CT_LEN` bytes encrypted with AES-256-GCM using AAD =
                  `MAGIC || chunk_index (uint64 BE) || is_final (uint8)`

Security properties:
- Authenticated encryption (AES-256-GCM): any bit flip, chunk reordering,
  chunk substitution, truncation, or trailing garbage fails authentication.
- Streaming I/O: supports piping directly from `pg_dump` and into `pg_restore`
  so unencrypted production dumps are NEVER written to disk.
- Key is read exclusively from environment variable (`BACKUP_ENCRYPTION_KEY`),
  never passed on the command line (avoids `ps` exposure).
"""

import argparse
import os
import secrets
import struct
import sys
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

MAGIC = b"TWIGGYGCM1"
SALT_LEN = 16
NONCE_LEN = 12
PBKDF2_ITERATIONS = 600_000
DEFAULT_CHUNK_SIZE = 65_536
MIN_PASSPHRASE_LENGTH = 16

_HEADER_STRUCT = struct.Struct(f"!{len(MAGIC)}s{SALT_LEN}s{NONCE_LEN}sI")
_CHUNK_HEADER_STRUCT = struct.Struct("!BI")
_AAD_STRUCT = struct.Struct(f"!{len(MAGIC)}sQB")


class BackupCryptoError(Exception):
    """Raised when backup authentication, format validation, or key validation fails."""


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


def encrypt_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    passphrase: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> int:
    """Encrypt `in_stream` into `out_stream` using chunked AES-256-GCM. Returns plaintext bytes."""
    if chunk_size < 1024 or chunk_size > 16 * 1024 * 1024:
        raise BackupCryptoError("chunk_size must be between 1 KiB and 16 MiB.")

    salt = secrets.token_bytes(SALT_LEN)
    base_nonce = secrets.token_bytes(NONCE_LEN)
    key = _derive_key(passphrase, salt)
    aesgcm = AESGCM(key)

    out_stream.write(_HEADER_STRUCT.pack(MAGIC, salt, base_nonce, chunk_size))

    chunk_index = 0
    total_plaintext = 0
    current = _read_exact(in_stream, chunk_size)

    while True:
        next_chunk = _read_exact(in_stream, chunk_size) if current else b""
        is_final = 1 if not next_chunk else 0
        aad = _AAD_STRUCT.pack(MAGIC, chunk_index, is_final)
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


def decrypt_or_verify_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO | None,
    passphrase: str,
) -> int:
    """Authenticate every AES-256-GCM chunk (and optionally write decrypted bytes to out_stream)."""
    header_bytes = _read_exact(in_stream, _HEADER_STRUCT.size)
    if len(header_bytes) != _HEADER_STRUCT.size:
        raise BackupCryptoError("Truncated or invalid encrypted backup header.")

    magic, salt, base_nonce, chunk_size = _HEADER_STRUCT.unpack(header_bytes)
    if magic != MAGIC:
        raise BackupCryptoError("Unrecognized backup magic header (expected TWIGGYGCM1).")
    if chunk_size < 1024 or chunk_size > 16 * 1024 * 1024:
        raise BackupCryptoError("Invalid chunk size in backup header.")

    key = _derive_key(passphrase, salt)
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
        if ct_len < 16 or ct_len > chunk_size + 16:
            raise BackupCryptoError("Invalid ciphertext length in encrypted backup.")

        ct = _read_exact(in_stream, ct_len)
        if len(ct) != ct_len:
            raise BackupCryptoError("Truncated ciphertext chunk in encrypted backup.")

        aad = _AAD_STRUCT.pack(MAGIC, chunk_index, is_final)
        nonce = _chunk_nonce(base_nonce, chunk_index)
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
    return total_plaintext


def _resolve_passphrase(env_var: str) -> str:
    val = os.environ.get(env_var, "")
    if not val.strip():
        raise BackupCryptoError(f"Required environment variable {env_var} is not set.")
    return val


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Authenticated AES-256-GCM streaming backup crypto utility."
    )
    parser.add_argument("action", choices=("encrypt", "verify", "decrypt"))
    parser.add_argument("--input", "-i", type=str, default="-", help="Input path or '-' for stdin.")
    parser.add_argument("--output", "-o", type=str, default="-", help="Output path or '-' for stdout.")
    parser.add_argument(
        "--key-env",
        type=str,
        default="BACKUP_ENCRYPTION_KEY",
        help="Environment variable containing the backup passphrase.",
    )
    args = parser.parse_args()

    try:
        passphrase = _resolve_passphrase(args.key_env)

        if args.action == "encrypt":
            in_fh = sys.stdin.buffer if args.input == "-" else open(args.input, "rb")
            if args.output == "-":
                out_fh = sys.stdout.buffer
            else:
                fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                out_fh = os.fdopen(fd, "wb")
            try:
                encrypt_stream(in_fh, out_fh, passphrase)
            finally:
                if args.input != "-":
                    in_fh.close()
                if args.output != "-":
                    out_fh.close()
            return 0

        if args.action == "verify":
            in_fh = sys.stdin.buffer if args.input == "-" else open(args.input, "rb")
            try:
                verified_bytes = decrypt_or_verify_stream(in_fh, None, passphrase)
            finally:
                if args.input != "-":
                    in_fh.close()
            print(f"AUTHENTICATED_OK plaintext_bytes={verified_bytes}")
            return 0

        # decrypt
        in_fh = sys.stdin.buffer if args.input == "-" else open(args.input, "rb")
        if args.output == "-":
            out_fh = sys.stdout.buffer
        else:
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            out_fh = os.fdopen(fd, "wb")
        try:
            decrypt_or_verify_stream(in_fh, out_fh, passphrase)
        finally:
            if args.input != "-":
                in_fh.close()
            if args.output != "-":
                out_fh.close()
        return 0
    except BackupCryptoError as exc:
        print(f"BACKUP_CRYPTO_ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
