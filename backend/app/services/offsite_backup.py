"""Opt-in off-site encrypted backup upload, post-upload verification, retention pruning & download (O-4, Wave 4A.1).

Supports:
- `s3://<bucket>/<prefix>` (Amazon S3 / S3-compatible via `aws s3`)
- `gs://<bucket>/<prefix>` (Google Cloud Storage via `gcloud storage`)
- `file://<absolute-dir>` (local mounted off-site mirror & hermetic test backend)

Safety invariants:
1. Only authenticated encrypted `.dump.gcm` archives are uploaded (verified locally first).
2. Every uploaded manifest uses the `TWIGGYMANIFEST1` format signed with a domain-separated
   HMAC-SHA256 authentication tag covering `manifest_version`, `filename`, `sha256`,
   `size_bytes`, `format`, `key_id`, `plaintext_bytes`, `uploaded_at`, `mac_alg`, and `mac_salt`.
3. Every upload is verified AFTER upload by reading back BOTH the ciphertext and the manifest,
   verifying the manifest HMAC + bindings, matching SHA-256, and authenticating every
   AES-256-GCM chunk without writing plaintext to disk.
4. Retention pruning enforces a hard floor of `MIN_VERIFIED_BACKUPS_TO_KEEP = 3` counting ONLY
   archives that pass manifest HMAC authentication + object name/size + SHA-256 + full AES-GCM
   authentication, ordered strictly by authenticated `uploaded_at` UTC timestamps. Unauthenticated
   legacy manifests are never accepted as authenticated and never drive destructive pruning.
5. Cloud transport/download failures during verification abort pruning immediately before any
   object deletion occurs. Local backup pruning is strictly skipped if off-site upload failed.
"""

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlparse

from app.services.backup_crypto import (
    BackupCryptoError,
    _load_keyring_from_env,
    _resolve_passphrase,
    decrypt_or_verify_stream_with_meta,
    sha256_file,
    sign_backup_manifest,
    verify_backup_manifest,
)

MIN_VERIFIED_BACKUPS_TO_KEEP = 3

_NOT_FOUND_MARKERS = (
    "404",
    "nosuchkey",
    "not found",
    "does not exist",
    "matched no objects",
    "no urls matched",
)


class OffsiteBackupError(Exception):
    """Raised when off-site upload, verification, download, or retention fails."""


@dataclass(frozen=True)
class UploadVerificationResult:
    uri: str
    filename: str
    sha256: str
    size_bytes: int
    format: str
    key_id: str | None
    plaintext_bytes: int
    verified: bool
    manifest_authenticated: bool = True


def _is_not_found_error(exc: OffsiteBackupError) -> bool:
    lowered = str(exc).lower()
    return any(marker in lowered for marker in _NOT_FOUND_MARKERS)


@dataclass(frozen=True)
class RetentionPruneResult:
    target: str
    kept_verified: int
    pruned_files: list[str]
    skipped_reason: str | None = None
    unverified_ignored: list[str] | None = None


def _parse_offsite_uri(uri: str) -> tuple[str, str]:
    parsed = urlparse(uri.strip())
    scheme = parsed.scheme.lower()
    if scheme == "file":
        local_dir = Path(parsed.path).resolve()
        return "file", str(local_dir)
    if scheme in ("s3", "gs"):
        if not parsed.netloc:
            raise OffsiteBackupError(f"Off-site URI missing bucket name: {uri!r}")
        normalized = f"{scheme}://{parsed.netloc}/{parsed.path.lstrip('/')}".rstrip("/")
        return scheme, normalized
    raise OffsiteBackupError(
        f"Unsupported OFFSITE_BACKUP_URI scheme {scheme!r}. Supported: s3://, gs://, file://."
    )


def _run_cli(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise OffsiteBackupError(f"Required CLI tool not found: {cmd[0]}") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise OffsiteBackupError(
            f"Command {cmd[0]} failed (exit {exc.returncode}): {stderr[:300]}"
        ) from exc
    return proc.stdout


def _verify_archive_file(
    archive_path: Path,
    passphrase: str | None,
    keyring: dict[str, str] | None,
) -> tuple[str, str | None, int, str]:
    """Return `(format, key_id, plaintext_bytes, sha256)` after full AES-256-GCM verification."""
    with open(archive_path, "rb") as fh:
        meta, plaintext_bytes = decrypt_or_verify_stream_with_meta(
            fh,
            None,
            passphrase,
            keyring=keyring,
        )
    digest = sha256_file(str(archive_path))
    return meta.format, meta.key_id, plaintext_bytes, digest


def upload_and_verify_backup(
    local_archive: Path,
    offsite_uri: str,
    *,
    passphrase: str | None = None,
    keyring: dict[str, str] | None = None,
) -> UploadVerificationResult:
    """Verify local encrypted archive, upload it + manifest, and verify downloaded copy."""
    if not local_archive.is_file():
        raise OffsiteBackupError(f"Local backup file not found: {local_archive}")
    if not local_archive.name.endswith(".dump.gcm"):
        raise OffsiteBackupError("Only authenticated .dump.gcm archives may be uploaded.")

    fmt, key_id, plaintext_bytes, local_sha = _verify_archive_file(
        local_archive, passphrase, keyring
    )
    size_bytes = local_archive.stat().st_size
    scheme, base_target = _parse_offsite_uri(offsite_uri)

    manifest = sign_backup_manifest(
        filename=local_archive.name,
        sha256=local_sha,
        size_bytes=size_bytes,
        format=fmt,
        key_id=key_id,
        plaintext_bytes=plaintext_bytes,
        uploaded_at=datetime.now(timezone.utc).isoformat(),
        passphrase=passphrase,
        keyring=keyring,
    )

    with tempfile.TemporaryDirectory(prefix="twiggy_offsite_verify_") as tmpdir:
        tmp_path = Path(tmpdir)
        manifest_local = tmp_path / f"{local_archive.name}.manifest.json"
        manifest_local.write_text(json.dumps(manifest, sort_keys=True, indent=2), encoding="utf-8")
        os.chmod(manifest_local, 0o600)

        if scheme == "file":
            dest_dir = Path(base_target)
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_archive = dest_dir / local_archive.name
            dest_manifest = dest_dir / f"{local_archive.name}.manifest.json"

            tmp_dest = dest_dir / f".{local_archive.name}.tmp.{os.getpid()}"
            shutil.copy2(local_archive, tmp_dest)
            os.chmod(tmp_dest, 0o600)
            os.replace(tmp_dest, dest_archive)

            tmp_mf = dest_dir / f".{local_archive.name}.manifest.tmp.{os.getpid()}"
            shutil.copy2(manifest_local, tmp_mf)
            os.chmod(tmp_mf, 0o600)
            os.replace(tmp_mf, dest_manifest)

            remote_uri = f"file://{dest_archive}"
            readback_path = dest_archive
            readback_manifest_path = dest_manifest
        elif scheme == "s3":
            remote_uri = f"{base_target}/{local_archive.name}"
            remote_manifest = f"{remote_uri}.manifest.json"
            _run_cli(["aws", "s3", "cp", str(local_archive), remote_uri, "--only-show-errors"])
            _run_cli(["aws", "s3", "cp", str(manifest_local), remote_manifest, "--only-show-errors"])
            readback_path = tmp_path / "readback.dump.gcm"
            readback_manifest_path = tmp_path / "readback.manifest.json"
            _run_cli(["aws", "s3", "cp", remote_uri, str(readback_path), "--only-show-errors"])
            _run_cli(
                ["aws", "s3", "cp", remote_manifest, str(readback_manifest_path), "--only-show-errors"]
            )
        else:  # gs
            remote_uri = f"{base_target}/{local_archive.name}"
            remote_manifest = f"{remote_uri}.manifest.json"
            _run_cli(["gcloud", "storage", "cp", str(local_archive), remote_uri])
            _run_cli(["gcloud", "storage", "cp", str(manifest_local), remote_manifest])
            readback_path = tmp_path / "readback.dump.gcm"
            readback_manifest_path = tmp_path / "readback.manifest.json"
            _run_cli(["gcloud", "storage", "cp", remote_uri, str(readback_path)])
            _run_cli(["gcloud", "storage", "cp", remote_manifest, str(readback_manifest_path)])

        # Post-upload verification: SHA-256 + full AES-256-GCM + authenticated manifest verification.
        rb_size = readback_path.stat().st_size
        rb_fmt, rb_key_id, rb_plaintext, rb_sha = _verify_archive_file(
            readback_path, passphrase, keyring
        )
        if (
            rb_sha != local_sha
            or rb_size != size_bytes
            or rb_plaintext != plaintext_bytes
            or rb_fmt != fmt
            or rb_key_id != key_id
        ):
            raise OffsiteBackupError(
                f"Post-upload integrity mismatch for {remote_uri}: expected sha256={local_sha}, got {rb_sha}"
            )
        try:
            rb_manifest = json.loads(readback_manifest_path.read_text(encoding="utf-8"))
            verify_backup_manifest(
                rb_manifest,
                passphrase=passphrase,
                keyring=keyring,
                expected_filename=local_archive.name,
                expected_sha256=rb_sha,
                expected_size_bytes=rb_size,
                expected_format=rb_fmt,
                expected_key_id=rb_key_id,
                expected_plaintext_bytes=rb_plaintext,
            )
        except (BackupCryptoError, json.JSONDecodeError, OSError) as exc:
            raise OffsiteBackupError(
                f"Post-upload manifest authentication failed for {remote_uri}: {exc}"
            ) from exc

    return UploadVerificationResult(
        uri=remote_uri,
        filename=local_archive.name,
        sha256=local_sha,
        size_bytes=size_bytes,
        format=fmt,
        key_id=key_id,
        plaintext_bytes=plaintext_bytes,
        verified=True,
        manifest_authenticated=True,
    )


def list_offsite_archives(offsite_uri: str) -> list[str]:
    """List `.dump.gcm` archive filenames stored at `offsite_uri`, newest-first by name/mtime."""
    scheme, base_target = _parse_offsite_uri(offsite_uri)
    if scheme == "file":
        dest_dir = Path(base_target)
        if not dest_dir.is_dir():
            return []
        files = [
            p for p in dest_dir.iterdir()
            if p.is_file() and p.name.endswith(".dump.gcm") and not p.name.startswith(".")
        ]
        files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        return [p.name for p in files]

    if scheme == "s3":
        out = _run_cli(["aws", "s3", "ls", f"{base_target}/"])
        names = [
            line.split()[-1]
            for line in out.splitlines()
            if line.strip() and line.split()[-1].endswith(".dump.gcm")
        ]
        return sorted(names, reverse=True)

    # gs
    out = _run_cli(["gcloud", "storage", "ls", f"{base_target}/"])
    names = [
        line.strip().rstrip("/").split("/")[-1]
        for line in out.splitlines()
        if line.strip().endswith(".dump.gcm")
    ]
    return sorted(names, reverse=True)


def download_and_verify_backup(
    offsite_uri: str,
    dest_path: Path,
    *,
    filename: str | None = None,
    passphrase: str | None = None,
    keyring: dict[str, str] | None = None,
    require_authenticated_manifest: bool = True,
) -> UploadVerificationResult:
    """Download a specific or latest off-site `.dump.gcm` archive and verify manifest HMAC + checksum + GCM tags."""
    scheme, base_target = _parse_offsite_uri(offsite_uri)
    chosen = filename
    if not chosen:
        archives = list_offsite_archives(offsite_uri)
        if not archives:
            raise OffsiteBackupError(f"No .dump.gcm archives found at {offsite_uri}")
        chosen = archives[0]

    if "/" in chosen or "\\" in chosen or ".." in chosen or not chosen.endswith(".dump.gcm"):
        raise OffsiteBackupError(f"Invalid archive filename: {chosen!r}")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_target = dest_path.parent / f".{dest_path.name}.dl.{os.getpid()}"
    mf_tmp = tmp_target.with_suffix(".manifest.json")
    manifest_data: object | None = None
    manifest_found = False

    try:
        if scheme == "file":
            src_file = Path(base_target) / chosen
            if not src_file.is_file():
                raise OffsiteBackupError(f"Off-site archive not found: {src_file}")
            shutil.copy2(src_file, tmp_target)
            src_manifest = Path(base_target) / f"{chosen}.manifest.json"
            if src_manifest.is_file():
                manifest_found = True
                try:
                    manifest_data = json.loads(src_manifest.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    raise OffsiteBackupError(
                        f"Malformed backup manifest JSON for {chosen}: {exc}"
                    ) from exc
            remote_uri = f"file://{src_file}"
        elif scheme == "s3":
            remote_uri = f"{base_target}/{chosen}"
            _run_cli(["aws", "s3", "cp", remote_uri, str(tmp_target), "--only-show-errors"])
            try:
                _run_cli(
                    ["aws", "s3", "cp", f"{remote_uri}.manifest.json", str(mf_tmp), "--only-show-errors"]
                )
                manifest_found = True
                manifest_data = json.loads(mf_tmp.read_text(encoding="utf-8"))
            except OffsiteBackupError as exc:
                if not _is_not_found_error(exc):
                    raise
                manifest_data = None
            except json.JSONDecodeError as exc:
                raise OffsiteBackupError(
                    f"Malformed backup manifest JSON for {chosen}: {exc}"
                ) from exc
            finally:
                mf_tmp.unlink(missing_ok=True)
        else:  # gs
            remote_uri = f"{base_target}/{chosen}"
            _run_cli(["gcloud", "storage", "cp", remote_uri, str(tmp_target)])
            try:
                _run_cli(["gcloud", "storage", "cp", f"{remote_uri}.manifest.json", str(mf_tmp)])
                manifest_found = True
                manifest_data = json.loads(mf_tmp.read_text(encoding="utf-8"))
            except OffsiteBackupError as exc:
                if not _is_not_found_error(exc):
                    raise
                manifest_data = None
            except json.JSONDecodeError as exc:
                raise OffsiteBackupError(
                    f"Malformed backup manifest JSON for {chosen}: {exc}"
                ) from exc
            finally:
                mf_tmp.unlink(missing_ok=True)

        os.chmod(tmp_target, 0o600)
        dl_size = tmp_target.stat().st_size
        fmt, key_id, plaintext_bytes, dl_sha = _verify_archive_file(
            tmp_target, passphrase, keyring
        )

        manifest_authenticated = False
        if manifest_found:
            try:
                verify_backup_manifest(
                    manifest_data,
                    passphrase=passphrase,
                    keyring=keyring,
                    expected_filename=chosen,
                    expected_sha256=dl_sha,
                    expected_size_bytes=dl_size,
                    expected_format=fmt,
                    expected_key_id=key_id,
                    expected_plaintext_bytes=plaintext_bytes,
                )
                manifest_authenticated = True
            except BackupCryptoError as exc:
                raise OffsiteBackupError(
                    f"Off-site backup manifest authentication failed for {chosen}: {exc}"
                ) from exc
        elif require_authenticated_manifest:
            raise OffsiteBackupError(
                f"Off-site backup {chosen} is missing its authenticated TWIGGYMANIFEST1 manifest."
            )

        os.replace(tmp_target, dest_path)
        os.chmod(dest_path, 0o600)
    except Exception:
        tmp_target.unlink(missing_ok=True)
        mf_tmp.unlink(missing_ok=True)
        raise

    return UploadVerificationResult(
        uri=remote_uri,
        filename=chosen,
        sha256=dl_sha,
        size_bytes=dest_path.stat().st_size,
        format=fmt,
        key_id=key_id,
        plaintext_bytes=plaintext_bytes,
        verified=True,
        manifest_authenticated=manifest_authenticated,
    )


def prune_local_backups(
    backup_dir: Path,
    *,
    keep_count: int = 7,
    offsite_upload_required: bool = False,
    offsite_upload_succeeded: bool = True,
    passphrase: str | None = None,
    keyring: dict[str, str] | None = None,
) -> RetentionPruneResult:
    """Safely prune old local backups while enforcing >=3 verified backups and upload-failure guard."""
    if offsite_upload_required and not offsite_upload_succeeded:
        return RetentionPruneResult(
            target=str(backup_dir),
            kept_verified=0,
            pruned_files=[],
            skipped_reason="offsite_upload_failed",
        )

    effective_keep = max(MIN_VERIFIED_BACKUPS_TO_KEEP, keep_count)
    if not backup_dir.is_dir():
        return RetentionPruneResult(target=str(backup_dir), kept_verified=0, pruned_files=[])

    candidates = [
        p for p in backup_dir.iterdir()
        if p.is_file() and p.name.endswith(".dump.gcm") and not p.name.startswith(".")
    ]
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)

    verified_files: list[Path] = []
    for path in candidates:
        try:
            _verify_archive_file(path, passphrase, keyring)
            verified_files.append(path)
        except BackupCryptoError:
            # Never count unverified/corrupted files toward the minimum 3 verified backups!
            continue

    if len(verified_files) <= effective_keep:
        return RetentionPruneResult(
            target=str(backup_dir),
            kept_verified=len(verified_files),
            pruned_files=[],
        )

    to_keep = set(verified_files[:effective_keep])
    pruned: list[str] = []
    for path in verified_files[effective_keep:]:
        if path in to_keep:
            continue
        path.unlink(missing_ok=True)
        manifest = path.parent / f"{path.name}.manifest.json"
        manifest.unlink(missing_ok=True)
        pruned.append(path.name)

    return RetentionPruneResult(
        target=str(backup_dir),
        kept_verified=len(to_keep),
        pruned_files=pruned,
    )


def _parse_manifest_uploaded_at(manifest: dict[str, object]) -> datetime | None:
    raw_ts = manifest.get("uploaded_at")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _verify_offsite_archive_and_manifest(
    archive_path: Path,
    manifest_path: Path,
    expected_name: str,
    *,
    passphrase: str | None,
    keyring: dict[str, str] | None,
) -> tuple[bool, datetime | None]:
    """Verify all four retention gates: manifest HMAC, filename+size, SHA-256, and full AES-GCM."""
    try:
        if not archive_path.is_file() or not manifest_path.is_file():
            return False, None
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        actual_size = archive_path.stat().st_size
        # 1. Cryptographically authenticate manifest first (never trust unauthenticated timestamps).
        verified_manifest = verify_backup_manifest(
            manifest,
            passphrase=passphrase,
            keyring=keyring,
            expected_filename=expected_name,
            expected_size_bytes=actual_size,
        )
        uploaded_at = _parse_manifest_uploaded_at(verified_manifest)
        if uploaded_at is None:
            return False, None

        # 2. Authenticate full AES-256-GCM archive + SHA-256 and bind all metadata back to manifest.
        fmt, key_id, plaintext_bytes, actual_sha = _verify_archive_file(
            archive_path, passphrase, keyring
        )
        verify_backup_manifest(
            verified_manifest,
            passphrase=passphrase,
            keyring=keyring,
            expected_filename=expected_name,
            expected_sha256=actual_sha,
            expected_size_bytes=actual_size,
            expected_format=fmt,
            expected_key_id=key_id,
            expected_plaintext_bytes=plaintext_bytes,
        )
        return True, uploaded_at
    except (BackupCryptoError, OSError, json.JSONDecodeError):
        return False, None


def _verify_remote_cloud_archive(
    scheme: str,
    base_target: str,
    name: str,
    *,
    passphrase: str | None,
    keyring: dict[str, str] | None,
) -> tuple[bool, datetime | None]:
    """Download remote manifest + ciphertext to temp dir and verify manifest HMAC, SHA-256 & AES-GCM.

    - Returns `(False, None)` when an object is missing its manifest (404), has an unauthenticated/
      tampered manifest, mismatches size/filename/SHA-256, or fails AES-256-GCM authentication.
    - Re-raises `OffsiteBackupError` on non-404 cloud transport/download failures so pruning
      aborts safely without deleting any recoverable backups.
    - Never writes plaintext to disk and cleans up temp ciphertext immediately.
    """
    if "/" in name or "\\" in name or ".." in name or not name.endswith(".dump.gcm"):
        return False, None

    target_obj = f"{base_target}/{name}"
    manifest_obj = f"{target_obj}.manifest.json"
    with tempfile.TemporaryDirectory(prefix="twiggy_remote_verify_") as tmpdir:
        tmp_dir = Path(tmpdir)
        mf_path = tmp_dir / "manifest.json"
        arc_path = tmp_dir / "archive.dump.gcm"

        try:
            if scheme == "s3":
                _run_cli(["aws", "s3", "cp", manifest_obj, str(mf_path), "--only-show-errors"])
            else:
                _run_cli(["gcloud", "storage", "cp", manifest_obj, str(mf_path)])
        except OffsiteBackupError as exc:
            if _is_not_found_error(exc):
                # Object has no manifest -> unverified (never count toward >=3 floor).
                return False, None
            # Transient/transport/auth failure -> abort pruning safely!
            raise

        try:
            if scheme == "s3":
                _run_cli(["aws", "s3", "cp", target_obj, str(arc_path), "--only-show-errors"])
            else:
                _run_cli(["gcloud", "storage", "cp", target_obj, str(arc_path)])
        except OffsiteBackupError as exc:
            if _is_not_found_error(exc):
                return False, None
            raise

        os.chmod(arc_path, 0o600)
        return _verify_offsite_archive_and_manifest(
            arc_path,
            mf_path,
            name,
            passphrase=passphrase,
            keyring=keyring,
        )


def prune_offsite_backups(
    offsite_uri: str,
    *,
    keep_count: int = 14,
    passphrase: str | None = None,
    keyring: dict[str, str] | None = None,
) -> RetentionPruneResult:
    """Safely prune old off-site backups, never removing the last 3 cryptographically verified backups.

    Across `file://`, `s3://`, and `gs://`:
    - Counts an archive toward the protected `>= 3` floor ONLY after:
      (1) manifest `TWIGGYMANIFEST1` HMAC-SHA256 authentication,
      (2) archive object name & byte-size match,
      (3) SHA-256 digest match, AND
      (4) full AES-256-GCM archive authentication.
    - Orders verified backups strictly by authenticated manifest `uploaded_at` UTC timestamp.
    - Never accepts unauthenticated legacy manifests as verified or lets them trigger pruning.
    - Aborts pruning safely (raising `OffsiteBackupError` before any delete) if cloud download
      or listing fails due to transport/service errors.
    """
    effective_keep = max(MIN_VERIFIED_BACKUPS_TO_KEEP, keep_count)
    scheme, base_target = _parse_offsite_uri(offsite_uri)

    archives = list_offsite_archives(offsite_uri)
    verified_entries: list[tuple[datetime, str]] = []
    unverified_names: list[str] = []

    if scheme == "file":
        dest_dir = Path(base_target)
        for name in archives:
            arc_path = dest_dir / name
            mf_path = dest_dir / f"{name}.manifest.json"
            ok, uploaded_at = _verify_offsite_archive_and_manifest(
                arc_path,
                mf_path,
                name,
                passphrase=passphrase,
                keyring=keyring,
            )
            if ok and uploaded_at is not None:
                verified_entries.append((uploaded_at, name))
            else:
                unverified_names.append(name)
    else:
        for name in archives:
            ok, uploaded_at = _verify_remote_cloud_archive(
                scheme,
                base_target,
                name,
                passphrase=passphrase,
                keyring=keyring,
            )
            if ok and uploaded_at is not None:
                verified_entries.append((uploaded_at, name))
            else:
                unverified_names.append(name)

    # Order genuinely verified backups newest-first by authenticated uploaded_at timestamp.
    verified_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)

    if len(verified_entries) <= effective_keep:
        return RetentionPruneResult(
            target=offsite_uri,
            kept_verified=len(verified_entries),
            pruned_files=[],
            unverified_ignored=unverified_names,
        )

    to_delete = [name for _ts, name in verified_entries[effective_keep:]]
    pruned: list[str] = []
    for name in to_delete:
        if scheme == "file":
            dest_dir = Path(base_target)
            (dest_dir / name).unlink(missing_ok=True)
            (dest_dir / f"{name}.manifest.json").unlink(missing_ok=True)
        elif scheme == "s3":
            target_obj = f"{base_target}/{name}"
            _run_cli(["aws", "s3", "rm", target_obj, "--only-show-errors"])
            try:
                _run_cli(["aws", "s3", "rm", f"{target_obj}.manifest.json", "--only-show-errors"])
            except OffsiteBackupError:
                pass
        else:
            target_obj = f"{base_target}/{name}"
            _run_cli(["gcloud", "storage", "rm", target_obj])
            try:
                _run_cli(["gcloud", "storage", "rm", f"{target_obj}.manifest.json"])
            except OffsiteBackupError:
                pass
        pruned.append(name)

    return RetentionPruneResult(
        target=offsite_uri,
        kept_verified=effective_keep,
        pruned_files=pruned,
        unverified_ignored=unverified_names,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Off-site encrypted backup upload, verification, retention pruning & download (O-4)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser("upload")
    p_up.add_argument("--input", required=True, type=Path)
    p_up.add_argument("--uri", required=True, type=str)

    p_dl = sub.add_parser("download")
    p_dl.add_argument("--uri", required=True, type=str)
    p_dl.add_argument("--output", required=True, type=Path)
    p_dl.add_argument("--filename", default=None, type=str)

    p_pl = sub.add_parser("prune-local")
    p_pl.add_argument("--dir", required=True, type=Path)
    p_pl.add_argument("--keep", type=int, default=7)
    p_pl.add_argument("--offsite-required", action="store_true")
    p_pl.add_argument("--offsite-failed", action="store_true")

    p_po = sub.add_parser("prune-offsite")
    p_po.add_argument("--uri", required=True, type=str)
    p_po.add_argument("--keep", type=int, default=14)

    args = parser.parse_args()
    try:
        keyring = _load_keyring_from_env()
        passphrase = _resolve_passphrase("BACKUP_ENCRYPTION_KEY", required=(keyring is None))

        if args.command == "upload":
            res = upload_and_verify_backup(
                args.input, args.uri, passphrase=passphrase, keyring=keyring
            )
            print(json.dumps(asdict(res), sort_keys=True))
            return 0
        if args.command == "download":
            res = download_and_verify_backup(
                args.uri,
                args.output,
                filename=args.filename,
                passphrase=passphrase,
                keyring=keyring,
            )
            print(json.dumps(asdict(res), sort_keys=True))
            return 0
        if args.command == "prune-local":
            res = prune_local_backups(
                args.dir,
                keep_count=args.keep,
                offsite_upload_required=args.offsite_required,
                offsite_upload_succeeded=(not args.offsite_failed),
                passphrase=passphrase,
                keyring=keyring,
            )
            print(json.dumps(asdict(res), sort_keys=True))
            return 0
        if args.command == "prune-offsite":
            res = prune_offsite_backups(
                args.uri,
                keep_count=args.keep,
                passphrase=passphrase,
                keyring=keyring,
            )
            print(json.dumps(asdict(res), sort_keys=True))
            return 0
        return 2
    except (OffsiteBackupError, BackupCryptoError) as exc:
        print(
            json.dumps(
                {"event": "offsite_backup_error", "status": "failed", "error": str(exc)},
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
