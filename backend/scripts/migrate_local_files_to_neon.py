#!/usr/bin/env python3
"""Safe migration utility: transfer legacy local HRMS files to Neon Object Storage.

Safety guarantees:
- Defaults to --dry-run (read-only audit; modifies neither Neon S3 nor PostgreSQL).
- Pass --execute explicitly to upload files and update DB storage_path references.
- Verifies SHA-256 of every uploaded Neon object BEFORE updating the DB row.
- Never removes old local files unless --remove-local-after-verify is also passed.
- Reports missing legacy files honestly (must be re-uploaded; never fabricates files).
- Never prints database URLs, credentials, or secret keys.
"""
from __future__ import annotations

import argparse
import hashlib
import mimetypes
import os
import sys
from pathlib import Path
from typing import Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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
    verify_storage_checksum,
    write_storage_object,
)


def _guess_mime(path: str, fallback: str = "application/octet-stream") -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or fallback


def _safe_segment(val: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in (val or "unknown"))


def _migrate_one(
    local_path: str,
    target_key: str,
    mime_type: str,
    dry_run: bool,
    remove_local: bool,
) -> Tuple[str, str]:
    """Return (status, new_ref_or_reason). status in {'ALREADY_S3','MISSING','WOULD_MIGRATE','MIGRATED','VERIFY_FAILED'}."""
    if not local_path:
        return "SKIPPED", "empty"
    if is_object_key(local_path):
        return "ALREADY_S3", local_path
    abs_path = os.path.abspath(local_path)
    if not os.path.isfile(abs_path):
        return "MISSING", f"local file not found: {os.path.basename(local_path)}"

    with open(abs_path, "rb") as handle:
        data = handle.read()
    expected_sha = hashlib.sha256(data).hexdigest()

    if dry_run:
        return "WOULD_MIGRATE", f"{target_key} (sha256={expected_sha[:12]}..., {len(data)} bytes)"

    stored_ref = write_storage_object(data, target_key, mime_type)
    if not verify_storage_checksum(stored_ref, expected_sha):
        return "VERIFY_FAILED", f"SHA-256 verification failed for {target_key}"

    if remove_local and os.path.isfile(abs_path):
        try:
            os.remove(abs_path)
        except OSError:
            pass
    return "MIGRATED", stored_ref


def run_migration(dry_run: bool = True, remove_local: bool = False) -> Dict[str, int]:
    if not dry_run and not object_storage_enabled():
        raise RuntimeError(
            "Neon Object Storage env vars (AWS_ENDPOINT_URL_S3, AWS_REGION, AWS_ACCESS_KEY_ID, "
            "AWS_SECRET_ACCESS_KEY, S3_BUCKET_NAME) must be set before running --execute."
        )

    counts = {"ALREADY_S3": 0, "MIGRATED": 0, "WOULD_MIGRATE": 0, "MISSING": 0, "VERIFY_FAILED": 0}
    missing_report: List[str] = []

    db = SessionLocal()
    try:
        # 1. DocumentTemplate
        for tpl in db.query(DocumentTemplate).all():
            fname = os.path.basename(tpl.stored_filename or tpl.storage_path or f"tpl_{tpl.id}.docx")
            key = f"hrms/letter_templates/{fname}"
            st, info = _migrate_one(
                tpl.storage_path,
                key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                dry_run,
                remove_local,
            )
            if st in counts:
                counts[st] += 1
            if st == "MIGRATED":
                tpl.storage_path = info
            elif st == "MISSING":
                missing_report.append(f"document_templates.id={tpl.id} ({tpl.name} v{tpl.version}): {info}")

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
                st, info = _migrate_one(val, key, mime, dry_run, remove_local)
                if st in counts:
                    counts[st] += 1
                if st == "MIGRATED":
                    setattr(doc, col, info)
                elif st == "MISSING":
                    missing_report.append(f"generated_documents.id={doc.id}.{col} ({doc.document_number}): {info}")

        # 3. EmployeeDocument
        for edoc in db.query(EmployeeDocument).all():
            emp_seg = _safe_segment(edoc.employee_id)
            fname = os.path.basename(edoc.stored_filename or edoc.storage_path or f"doc_{edoc.id}")
            key = f"hrms/employee_documents/{emp_seg}/{fname}"
            st, info = _migrate_one(
                edoc.storage_path,
                key,
                edoc.mime_type or _guess_mime(fname),
                dry_run,
                remove_local,
            )
            if st in counts:
                counts[st] += 1
            if st == "MIGRATED":
                edoc.storage_path = info
            elif st == "MISSING":
                missing_report.append(f"employee_documents.id={edoc.id} ({edoc.employee_id}): {info}")

        # 4. AttendanceAttachment
        for att in db.query(AttendanceAttachment).all():
            emp_seg = _safe_segment(att.employee_id)
            fname = os.path.basename(att.stored_filename or att.storage_path or f"att_{att.id}")
            key = f"hrms/attendance_attachments/{emp_seg}/{fname}"
            st, info = _migrate_one(
                att.storage_path,
                key,
                att.mime_type or _guess_mime(fname),
                dry_run,
                remove_local,
            )
            if st in counts:
                counts[st] += 1
            if st == "MIGRATED":
                att.storage_path = info
            elif st == "MISSING":
                missing_report.append(f"attendance_attachments.id={att.id} ({att.employee_id}): {info}")

        if not dry_run:
            db.commit()
    finally:
        db.close()

    mode = "DRY-RUN" if dry_run else "EXECUTE"
    print(f"[{mode}] Legacy-to-Neon migration summary: {counts}")
    if missing_report:
        print(f"[{mode}] Missing legacy files ({len(missing_report)}) — must be re-uploaded manually:")
        for line in missing_report:
            print(f"  - {line}")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate legacy local HRMS files to Neon Object Storage.")
    parser.add_argument("--execute", action="store_true", help="Perform uploads and update DB references (default is dry-run).")
    parser.add_argument("--remove-local-after-verify", action="store_true", help="Remove local file ONLY after SHA-256 verification in Neon.")
    args = parser.parse_args()
    run_migration(dry_run=not args.execute, remove_local=bool(args.execute and args.remove_local_after_verify))


if __name__ == "__main__":
    main()
