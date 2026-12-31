#!/usr/bin/env python3
"""Safe migration utility: transfer legacy local HRMS files to Neon Object Storage.

Safety guarantees:
- Defaults to --dry-run (read-only audit; modifies neither Neon S3 nor PostgreSQL).
- Pass --execute explicitly to upload files and update DB storage_path references.
- Enforces strict containment within settings.STORAGE_DIR (resolving symlinks)
  before reading, migrating, or deleting any legacy local file.
- Verifies SHA-256 of every uploaded Neon object BEFORE updating the DB row.
- Commits the PostgreSQL transaction FIRST; local source files are deleted ONLY
  after db.commit() succeeds (and only when --remove-local-after-verify is set).
  If db.commit() fails, rolls back and retains every original local file.
- Migrates legacy authority signatures (letter_signatures/signatures.json + images)
  idempotently, preserving signature IDs and metadata without creating duplicates.
- Reports missing legacy files honestly (must be re-uploaded; never fabricates files).
- Never prints database URLs, credentials, or secret keys.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings
from app.database import SessionLocal
from app.models import (
    AttendanceAttachment,
    DocumentTemplate,
    EmployeeDocument,
    GeneratedDocument,
)
from app.services.object_storage import (
    is_object_key,
    object_storage_enabled,
    read_storage_ref,
    storage_ref_exists,
    verify_storage_checksum,
    write_storage_object,
)


def _guess_mime(path: str, fallback: str = "application/octet-stream") -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or fallback


def _safe_segment(val: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in (val or "unknown"))


def _resolve_contained_local_path(local_path: str) -> Optional[str]:
    """Resolve absolute real path and verify strict containment within settings.STORAGE_DIR."""
    if not local_path:
        return None
    root = os.path.realpath(os.path.abspath(settings.STORAGE_DIR))
    candidate = os.path.realpath(os.path.abspath(local_path))
    try:
        if os.path.commonpath([root, candidate]) != root:
            return None
    except ValueError:
        return None
    if candidate == root:
        return None
    return candidate


def _safe_remove_contained_file(local_path: str) -> bool:
    """Delete a local file only if it is strictly contained within settings.STORAGE_DIR."""
    contained = _resolve_contained_local_path(local_path)
    if not contained or not os.path.isfile(contained):
        return False
    try:
        os.remove(contained)
        return True
    except OSError:
        return False


def _migrate_one(
    local_path: str,
    target_key: str,
    mime_type: str,
    dry_run: bool,
) -> Tuple[str, str, Optional[str]]:
    """Upload and SHA-256 verify one legacy file without deleting the local source.

    Returns (status, new_ref_or_reason, verified_local_path_for_cleanup).
    status in {'SKIPPED','ALREADY_S3','REJECTED_OUTSIDE_ROOT','MISSING','WOULD_MIGRATE','MIGRATED','VERIFY_FAILED'}.
    """
    if not local_path:
        return "SKIPPED", "empty", None
    if is_object_key(local_path):
        return "ALREADY_S3", local_path, None

    contained = _resolve_contained_local_path(local_path)
    if not contained:
        return "REJECTED_OUTSIDE_ROOT", f"path outside STORAGE_DIR: {os.path.basename(local_path)}", None
    if not os.path.isfile(contained):
        return "MISSING", f"local file not found: {os.path.basename(local_path)}", None

    with open(contained, "rb") as handle:
        data = handle.read()
    expected_sha = hashlib.sha256(data).hexdigest()

    if dry_run:
        return "WOULD_MIGRATE", f"{target_key} (sha256={expected_sha[:12]}..., {len(data)} bytes)", None

    stored_ref = write_storage_object(data, target_key, mime_type)
    if not verify_storage_checksum(stored_ref, expected_sha):
        return "VERIFY_FAILED", f"SHA-256 verification failed for {target_key}", None

    return "MIGRATED", stored_ref, contained


SIGNATURE_FILES_PREFIX = "hrms/letter_signatures/files/"


def _is_valid_signature_object_key(ref: object) -> bool:
    return isinstance(ref, str) and ref.startswith(SIGNATURE_FILES_PREFIX) and ".." not in ref and "\\" not in ref


def _migrate_legacy_signatures(
    dry_run: bool,
    counts: Dict[str, int],
    missing_report: List[str],
    rejected_report: List[str],
) -> Tuple[Set[str], Optional[str]]:
    """Migrate legacy letter_signatures/signatures.json and signature images into Neon Object Storage.

    Returns (verified_image_paths_to_cleanup, index_path_if_all_migrated).
    If ANY entry is malformed, missing, rejected, or unverified, returns (set(), None)
    so neither signatures.json nor any local signature images are deleted selectively.
    """
    verified_images: Set[str] = set()
    idx_raw = os.path.join(settings.STORAGE_DIR, "letter_signatures", "signatures.json")
    idx_path = _resolve_contained_local_path(idx_raw)
    if not idx_path or not os.path.isfile(idx_path):
        return verified_images, None

    try:
        with open(idx_path, "r", encoding="utf-8") as handle:
            items = json.load(handle)
        if not isinstance(items, list):
            counts["VERIFY_FAILED"] += 1
            missing_report.append("letter_signatures/signatures.json root is not a JSON list; retained.")
            return set(), None
    except Exception as exc:
        counts["VERIFY_FAILED"] += 1
        missing_report.append(f"letter_signatures/signatures.json unreadable: {exc}")
        return set(), None

    all_clean = True
    for idx_num, entry in enumerate(items):
        if not isinstance(entry, dict):
            all_clean = False
            counts["VERIFY_FAILED"] += 1
            missing_report.append(
                f"letter_signatures/signatures.json[{idx_num}] is malformed (non-object entry); retaining all local signature files."
            )
            continue

        raw_id = entry.get("id")
        sig_id = _safe_segment(str(raw_id)) if isinstance(raw_id, str) and raw_id.strip() else ""
        if not sig_id or sig_id == "unknown":
            all_clean = False
            counts["VERIFY_FAILED"] += 1
            missing_report.append(
                f"letter_signatures/signatures.json[{idx_num}] has missing or invalid id; retaining all local signature files."
            )
            continue

        src_path = str(entry.get("storage_path") or "")
        ext = os.path.splitext(src_path)[1].lower()
        if ext not in {".png", ".jpg", ".jpeg"}:
            ext = ".png"
        mime_type = "image/png" if ext == ".png" else "image/jpeg"
        file_key = f"{SIGNATURE_FILES_PREFIX}sig_{sig_id}{ext}"
        metadata_key = f"hrms/letter_signatures/metadata/{sig_id}.json"

        existing_meta: Optional[Dict[str, object]] = None
        if storage_ref_exists(metadata_key):
            try:
                parsed = json.loads(read_storage_ref(metadata_key).decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("Metadata JSON is not an object")
                existing_meta = parsed
            except Exception as exc:
                all_clean = False
                counts["VERIFY_FAILED"] += 1
                missing_report.append(
                    f"letter_signatures.id={sig_id}: existing Neon metadata JSON is invalid ({exc}); retaining local files."
                )
                continue

            existing_img_ref = existing_meta.get("storage_path")
            if _is_valid_signature_object_key(existing_img_ref) and storage_ref_exists(str(existing_img_ref)):
                counts["ALREADY_S3"] += 1
                contained = _resolve_contained_local_path(src_path) if src_path else None
                if contained and os.path.isfile(contained):
                    verified_images.add(contained)
                continue
            # Existing metadata exists, but its image object is missing or has an invalid prefix:
            # attempt safe restoration from local source below.

        st, info, cleanup_src = _migrate_one(src_path, file_key, mime_type, dry_run)
        if st in counts:
            counts[st] += 1

        if st == "MISSING":
            all_clean = False
            missing_report.append(
                f"letter_signatures.id={sig_id} ({entry.get('signatory_name', 'unknown')}): {info} — re-upload via Letters & Templates -> Authority Signatures."
            )
            continue
        if st == "REJECTED_OUTSIDE_ROOT":
            all_clean = False
            rejected_report.append(f"letter_signatures.id={sig_id}: {info}")
            continue
        if st == "VERIFY_FAILED":
            all_clean = False
            missing_report.append(f"letter_signatures.id={sig_id}: {info}")
            continue
        if st == "WOULD_MIGRATE":
            continue

        if st == "MIGRATED":
            base_meta = existing_meta if isinstance(existing_meta, dict) else {}
            meta_record = {
                "id": sig_id,
                "signatory_name": str(entry.get("signatory_name") or base_meta.get("signatory_name") or "").strip(),
                "signatory_designation": str(entry.get("signatory_designation") or base_meta.get("signatory_designation") or "").strip(),
                "original_filename": os.path.basename(
                    str(entry.get("original_filename") or base_meta.get("original_filename") or f"sig_{sig_id}{ext}")
                ),
                "created_at": str(entry.get("created_at") or base_meta.get("created_at") or datetime.now(timezone.utc).isoformat()),
                "storage_path": info,
            }
            meta_bytes = json.dumps(meta_record, ensure_ascii=False).encode("utf-8")
            meta_sha = hashlib.sha256(meta_bytes).hexdigest()
            meta_ref = write_storage_object(meta_bytes, metadata_key, "application/json")
            if not verify_storage_checksum(meta_ref, meta_sha):
                counts["VERIFY_FAILED"] += 1
                all_clean = False
                continue
            if cleanup_src:
                verified_images.add(cleanup_src)

    if not all_clean:
        return set(), None
    return verified_images, (idx_path if items else None)


def run_migration(dry_run: bool = True, remove_local: bool = False) -> Dict[str, int]:
    if not dry_run and not object_storage_enabled():
        raise RuntimeError(
            "Neon Object Storage env vars (AWS_ENDPOINT_URL_S3, AWS_REGION, AWS_ACCESS_KEY_ID, "
            "AWS_SECRET_ACCESS_KEY, S3_BUCKET_NAME) must be set before running --execute."
        )

    counts = {
        "ALREADY_S3": 0,
        "MIGRATED": 0,
        "WOULD_MIGRATE": 0,
        "MISSING": 0,
        "REJECTED_OUTSIDE_ROOT": 0,
        "VERIFY_FAILED": 0,
        "LOCAL_DELETED": 0,
    }
    missing_report: List[str] = []
    rejected_report: List[str] = []
    verified_local_paths: Set[str] = set()

    db = SessionLocal()
    try:
        # 1. DocumentTemplate
        for tpl in db.query(DocumentTemplate).all():
            fname = os.path.basename(tpl.stored_filename or tpl.storage_path or f"tpl_{tpl.id}.docx")
            key = f"hrms/letter_templates/{fname}"
            st, info, cleanup_path = _migrate_one(
                tpl.storage_path,
                key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                dry_run,
            )
            if st in counts:
                counts[st] += 1
            if st == "MIGRATED":
                tpl.storage_path = info
                if cleanup_path:
                    verified_local_paths.add(cleanup_path)
            elif st == "MISSING":
                missing_report.append(f"document_templates.id={tpl.id} ({tpl.name} v{tpl.version}): {info}")
            elif st == "REJECTED_OUTSIDE_ROOT":
                rejected_report.append(f"document_templates.id={tpl.id}: {info}")

        # 2. GeneratedDocument (storage_path, docx_storage_path, pdf_storage_path)
        for doc in db.query(GeneratedDocument).all():
            year_seg = str((doc.issued_at or doc.created_at).year) if (doc.issued_at or doc.created_at) else "legacy"
            for col in ("storage_path", "docx_storage_path", "pdf_storage_path"):
                val = getattr(doc, col, None)
                if not val:
                    continue
                fname = os.path.basename(val)
                key = f"hrms/generated_letters/{year_seg}/{fname}"
                mime = "application/pdf" if fname.lower().endswith(".pdf") else _guess_mime(
                    fname, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                )
                st, info, cleanup_path = _migrate_one(val, key, mime, dry_run)
                if st in counts:
                    counts[st] += 1
                if st == "MIGRATED":
                    setattr(doc, col, info)
                    if cleanup_path:
                        verified_local_paths.add(cleanup_path)
                elif st == "MISSING":
                    missing_report.append(f"generated_documents.id={doc.id}.{col} ({doc.document_number}): {info}")
                elif st == "REJECTED_OUTSIDE_ROOT":
                    rejected_report.append(f"generated_documents.id={doc.id}.{col}: {info}")

        # 3. EmployeeDocument
        for edoc in db.query(EmployeeDocument).all():
            emp_seg = _safe_segment(edoc.employee_id)
            fname = os.path.basename(edoc.stored_filename or edoc.storage_path or f"doc_{edoc.id}")
            key = f"hrms/employee_documents/{emp_seg}/{fname}"
            st, info, cleanup_path = _migrate_one(
                edoc.storage_path,
                key,
                edoc.mime_type or _guess_mime(fname),
                dry_run,
            )
            if st in counts:
                counts[st] += 1
            if st == "MIGRATED":
                edoc.storage_path = info
                if cleanup_path:
                    verified_local_paths.add(cleanup_path)
            elif st == "MISSING":
                missing_report.append(f"employee_documents.id={edoc.id} ({edoc.employee_id}): {info}")
            elif st == "REJECTED_OUTSIDE_ROOT":
                rejected_report.append(f"employee_documents.id={edoc.id}: {info}")

        # 4. AttendanceAttachment
        for att in db.query(AttendanceAttachment).all():
            emp_seg = _safe_segment(att.employee_id)
            fname = os.path.basename(att.stored_filename or att.storage_path or f"att_{att.id}")
            key = f"hrms/attendance_attachments/{emp_seg}/{fname}"
            st, info, cleanup_path = _migrate_one(
                att.storage_path,
                key,
                att.mime_type or _guess_mime(fname),
                dry_run,
            )
            if st in counts:
                counts[st] += 1
            if st == "MIGRATED":
                att.storage_path = info
                if cleanup_path:
                    verified_local_paths.add(cleanup_path)
            elif st == "MISSING":
                missing_report.append(f"attendance_attachments.id={att.id} ({att.employee_id}): {info}")
            elif st == "REJECTED_OUTSIDE_ROOT":
                rejected_report.append(f"attendance_attachments.id={att.id}: {info}")

        # 5. Legacy authority signatures (letter_signatures/signatures.json + images)
        sig_images, sig_idx_path = _migrate_legacy_signatures(dry_run, counts, missing_report, rejected_report)
        verified_local_paths.update(sig_images)
        if sig_idx_path:
            verified_local_paths.add(sig_idx_path)

        # Commit DB transaction BEFORE deleting any local files.
        if not dry_run:
            try:
                db.commit()
            except Exception:
                db.rollback()
                raise

            if remove_local:
                for path in sorted(verified_local_paths):
                    if _safe_remove_contained_file(path):
                        counts["LOCAL_DELETED"] += 1
    finally:
        db.close()

    mode = "DRY-RUN" if dry_run else "EXECUTE"
    print(f"[{mode}] Legacy-to-Neon migration summary: {counts}")
    if missing_report:
        print(f"[{mode}] Missing legacy files ({len(missing_report)}) — must be re-uploaded manually:")
        for line in missing_report:
            print(f"  - {line}")
    if rejected_report:
        print(f"[{mode}] Rejected paths outside STORAGE_DIR ({len(rejected_report)}):")
        for line in rejected_report:
            print(f"  - {line}")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate legacy local HRMS files to Neon Object Storage.")
    parser.add_argument("--execute", action="store_true", help="Perform uploads and update DB references (default is dry-run).")
    parser.add_argument("--remove-local-after-verify", action="store_true", help="Remove local file ONLY after SHA-256 verification and DB commit.")
    args = parser.parse_args()
    run_migration(dry_run=not args.execute, remove_local=bool(args.execute and args.remove_local_after_verify))


if __name__ == "__main__":
    main()
