"""Private Employee Document Repository (Self-Service + HR Verification).

Security controls:
- Magic-byte signature inspection (PDF, PNG, JPEG only) & extension allowlist
- File size enforcement (MAX_FILE_SIZE_MB) & empty-file rejection
- Random server-generated UUID storage keys inside STORAGE_DIR/employee_docs
- SHA-256 checksum recorded per document
- Strict object-level ownership checks on /api/me/documents/{id}/download
- Canonical path-traversal containment & sanitized Content-Disposition header
"""
import hashlib
import os
import re
import uuid
from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    AuditLog,
    Employee,
    EmployeeDocument,
    EmployeeEmergencyContact,
    EmployeeProfileDetail,
    Notification,
    User,
)
from app.rbac import require_permission
from app.routers.auth import get_client_ip
from app.routers.me import _require_linked_employee
from app.services.object_storage import read_storage_ref, write_storage_object

router = APIRouter(tags=["Employee Documents"])

ALLOWED_DOC_CATEGORIES = {"ID_PROOF", "EDUCATION", "EXPERIENCE", "MEDICAL", "OTHER"}
ALLOWED_SIGNATURES = {
    "application/pdf": [b"%PDF"],
    "image/png": [b"\x89PNG\r\n\x1a\n"],
    "image/jpeg": [b"\xff\xd8\xff"],
}


class DocumentVerifyRequest(BaseModel):
    status: str  # VERIFIED or REJECTED
    remarks: Optional[str] = None


def _docs_root() -> str:
    root = os.path.abspath(os.path.join(settings.STORAGE_DIR, "employee_docs"))
    os.makedirs(root, exist_ok=True)
    return root


def _save_private_document(file: UploadFile, employee_id: str):
    content = file.file.read()
    size = len(content)
    max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    if size == 0:
        raise HTTPException(status_code=400, detail="Uploaded document cannot be empty.")
    if size > max_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"Document exceeds maximum allowed size of {settings.MAX_FILE_SIZE_MB}MB.",
        )

    detected_mime = None
    for mime, sigs in ALLOWED_SIGNATURES.items():
        if any(content.startswith(sig) for sig in sigs):
            detected_mime = mime
            break
    if not detected_mime:
        raise HTTPException(
            status_code=400,
            detail="Unsupported or invalid file content. Only valid PDF, PNG, and JPEG files are permitted.",
        )

    if detected_mime == "application/pdf":
        for marker in (b"/JavaScript", b"/JS", b"/Launch", b"/OpenAction", b"/EmbeddedFile"):
            if marker in content:
                raise HTTPException(
                    status_code=400,
                    detail="Uploaded PDF contains disallowed active content or embedded scripts.",
                )

    orig_name = os.path.basename(file.filename or "document")
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in {".pdf", ".png", ".jpg", ".jpeg"}:
        ext = ".pdf" if detected_mime == "application/pdf" else (".png" if detected_mime == "image/png" else ".jpg")

    checksum = hashlib.sha256(content).hexdigest()
    safe_emp = re.sub(r"[^A-Za-z0-9_-]", "_", employee_id)
    stored_name = f"{safe_emp}_{uuid.uuid4().hex}{ext}"
    object_key = f"hrms/employee_documents/{safe_emp}/{stored_name}"
    storage_ref = write_storage_object(content, object_key, detected_mime)

    return orig_name, stored_name, storage_ref, detected_mime, size, checksum


def _serialize_doc(doc: EmployeeDocument) -> dict:
    return {
        "id": doc.id,
        "employee_id": doc.employee_id,
        "category": doc.category,
        "title": doc.title,
        "original_filename": doc.original_filename,
        "mime_type": doc.mime_type,
        "file_size": doc.file_size,
        "sha256_checksum": doc.sha256_checksum,
        "verification_status": doc.verification_status,
        "verified_at": doc.verified_at.isoformat() if doc.verified_at else None,
        "expiry_date": doc.expiry_date.isoformat() if doc.expiry_date else None,
        "created_at": doc.created_at.isoformat(),
    }


def _serve_verified_file(doc: EmployeeDocument) -> Response:
    try:
        content = read_storage_ref(doc.storage_path, allowed_local_root=settings.STORAGE_DIR)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Document file not found in secure storage.") from exc
    safe_name = re.sub(r'[\r\n"]', "_", doc.original_filename or f"document_{doc.id}")
    return Response(
        content=content,
        media_type=doc.mime_type or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@router.get("/api/me/documents")
def list_my_documents(
    current_user: User = Depends(require_permission("document.read.self")),
    db: Session = Depends(get_db),
):
    emp = _require_linked_employee(current_user, db)
    docs = (
        db.query(EmployeeDocument)
        .filter(EmployeeDocument.employee_id == emp.employee_id)
        .order_by(EmployeeDocument.created_at.desc())
        .all()
    )
    return [_serialize_doc(d) for d in docs]


@router.post("/api/me/documents", status_code=status.HTTP_201_CREATED)
def upload_my_document(
    request: Request,
    category: str = Form(...),
    title: str = Form(...),
    expiry_date: Optional[date] = Form(None),
    file: UploadFile = File(...),
    current_user: User = Depends(require_permission("employee.update.self")),
    db: Session = Depends(get_db),
):
    emp = _require_linked_employee(current_user, db)
    clean_cat = category.strip().upper()
    if clean_cat not in ALLOWED_DOC_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category. Allowed: {', '.join(sorted(ALLOWED_DOC_CATEGORIES))}",
        )
    clean_title = title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Document title is required.")

    orig_name, stored_name, target_path, mime_type, size, checksum = _save_private_document(file, emp.employee_id)

    doc = EmployeeDocument(
        employee_id=emp.employee_id,
        category=clean_cat,
        title=clean_title,
        original_filename=orig_name,
        stored_filename=stored_name,
        storage_path=target_path,
        mime_type=mime_type,
        file_size=size,
        sha256_checksum=checksum,
        verification_status="PENDING",
        expiry_date=expiry_date,
        uploaded_by_user_id=current_user.id,
    )
    db.add(doc)
    db.flush()
    db.add(
        AuditLog(
            actor=current_user.username,
            actor_role=current_user.role,
            action="EMPLOYEE_DOCUMENT_UPLOADED",
            entity_type="DOCUMENT",
            entity_id=str(doc.id),
            reason=f"Uploaded {clean_cat} document for {emp.employee_id}",
            ip_address=get_client_ip(request),
        )
    )
    db.add(
        Notification(
            recipient_role="ADMIN",
            event_type="DOCUMENT_UPLOADED",
            title=f"Document Pending Verification ({emp.employee_id})",
            message=f"{emp.name} uploaded {clean_cat} document '{clean_title}' for HR verification.",
            related_entity_type="DOCUMENT",
            related_entity_id=str(doc.id),
        )
    )
    db.commit()
    db.refresh(doc)
    return _serialize_doc(doc)


@router.get("/api/me/documents/{doc_id}/download")
def download_my_document(
    doc_id: int,
    request: Request,
    current_user: User = Depends(require_permission("document.read.self")),
    db: Session = Depends(get_db),
):
    emp = _require_linked_employee(current_user, db)
    doc = (
        db.query(EmployeeDocument)
        .filter(
            EmployeeDocument.id == doc_id,
            EmployeeDocument.employee_id == emp.employee_id,
        )
        .first()
    )
    if not doc:
        # Generic 404 prevents disclosing whether another employee's document ID exists
        raise HTTPException(status_code=404, detail="Document not found.")

    db.add(
        AuditLog(
            actor=current_user.username,
            actor_role=current_user.role,
            action="EMPLOYEE_DOCUMENT_DOWNLOADED",
            entity_type="DOCUMENT",
            entity_id=str(doc.id),
            reason="Employee downloaded own document",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    return _serve_verified_file(doc)


@router.get("/api/hr/employees/{employee_id}/documents")
def hr_list_employee_documents(
    employee_id: str,
    current_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    emp = db.query(Employee).filter(Employee.employee_id == employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")
    docs = (
        db.query(EmployeeDocument)
        .filter(EmployeeDocument.employee_id == employee_id)
        .order_by(EmployeeDocument.created_at.desc())
        .all()
    )
    return [_serialize_doc(d) for d in docs]


@router.post("/api/hr/documents/{doc_id}/verify")
def hr_verify_document(
    doc_id: int,
    payload: DocumentVerifyRequest,
    request: Request,
    hr_user: User = Depends(require_permission("employee.write")),
    db: Session = Depends(get_db),
):
    new_status = payload.status.strip().upper()
    if new_status not in {"VERIFIED", "REJECTED"}:
        raise HTTPException(status_code=400, detail="Status must be VERIFIED or REJECTED.")

    doc = db.query(EmployeeDocument).filter(EmployeeDocument.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")

    doc.verification_status = new_status
    doc.verified_by_user_id = hr_user.id
    doc.verified_at = datetime.now(timezone.utc)
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="EMPLOYEE_DOCUMENT_VERIFIED",
            entity_type="DOCUMENT",
            entity_id=str(doc.id),
            after_values=f'{{"verification_status": "{new_status}"}}',
            reason=payload.remarks or f"Document marked {new_status}",
            ip_address=get_client_ip(request),
        )
    )
    db.add(
        Notification(
            recipient_role="EMPLOYEE",
            recipient_id=doc.employee_id,
            event_type="DOCUMENT_VERIFIED",
            title=f"Document {new_status.title()}",
            message=f"Your document '{doc.title}' ({doc.category}) was marked {new_status} by HR.",
            related_entity_type="DOCUMENT",
            related_entity_id=str(doc.id),
        )
    )
    db.commit()
    db.refresh(doc)
    return _serialize_doc(doc)


@router.get("/api/hr/documents/{doc_id}/download")
def hr_download_document(
    doc_id: int,
    request: Request,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    doc = db.query(EmployeeDocument).filter(EmployeeDocument.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")

    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="HR_DOCUMENT_DOWNLOADED",
            entity_type="DOCUMENT",
            entity_id=str(doc.id),
            reason=f"HR downloaded document for {doc.employee_id}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    return _serve_verified_file(doc)


REQUIRED_DOC_CATEGORIES = ["ID_PROOF", "EDUCATION"]


@router.get("/api/hr/compliance-tracker")
def hr_profile_and_document_tracker(
    current_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    """HR/Super Admin tracker showing every employee's profile completion, emergency contacts, and document verification status."""
    employees = db.query(Employee).order_by(Employee.employee_id.asc()).all()
    profiles = {p.employee_id: p for p in db.query(EmployeeProfileDetail).all()}

    contacts_by_emp: dict[str, list] = {}
    for c in db.query(EmployeeEmergencyContact).all():
        contacts_by_emp.setdefault(c.employee_id, []).append({
            "id": c.id,
            "contact_name": c.contact_name,
            "relationship_type": c.relationship_type,
            "phone_number": c.phone_number,
        })

    docs_by_emp: dict[str, list[EmployeeDocument]] = {}
    for d in db.query(EmployeeDocument).order_by(EmployeeDocument.created_at.desc()).all():
        docs_by_emp.setdefault(d.employee_id, []).append(d)

    rows = []
    counts = {"total_employees": 0, "complete": 0, "pending_review": 0, "incomplete": 0, "total_pending_docs": 0}

    for emp in employees:
        counts["total_employees"] += 1
        prof = profiles.get(emp.employee_id)
        contacts = contacts_by_emp.get(emp.employee_id, [])
        docs = docs_by_emp.get(emp.employee_id, [])

        filled_fields = [
            bool(prof and prof.phone_number and prof.phone_number.strip()),
            bool(prof and prof.personal_email and prof.personal_email.strip()),
            bool(prof and prof.current_address and prof.current_address.strip()),
            bool(prof and prof.blood_group and prof.blood_group.strip()),
        ]
        profile_filled_count = sum(filled_fields)
        profile_complete = filled_fields[0] and filled_fields[1] and filled_fields[2]

        uploaded_cats = sorted({d.category for d in docs if d.verification_status != "REJECTED"})
        verified_cats = sorted({d.category for d in docs if d.verification_status == "VERIFIED"})
        missing_required = [cat for cat in REQUIRED_DOC_CATEGORIES if cat not in uploaded_cats]
        unverified_required = [cat for cat in REQUIRED_DOC_CATEGORIES if cat not in verified_cats]

        pending_docs = sum(1 for d in docs if d.verification_status == "PENDING")
        verified_docs = sum(1 for d in docs if d.verification_status == "VERIFIED")
        rejected_docs = sum(1 for d in docs if d.verification_status == "REJECTED")
        counts["total_pending_docs"] += pending_docs

        if profile_complete and len(contacts) > 0 and not unverified_required and pending_docs == 0:
            overall_status = "COMPLETE"
            counts["complete"] += 1
        elif pending_docs > 0:
            overall_status = "PENDING_REVIEW"
            counts["pending_review"] += 1
        else:
            overall_status = "INCOMPLETE"
            counts["incomplete"] += 1

        rows.append({
            "employee_id": emp.employee_id,
            "name": emp.name,
            "work_email": emp.work_email,
            "department": emp.department,
            "designation": emp.designation,
            "account_status": emp.account_status,
            "overall_status": overall_status,
            "profile_complete": profile_complete,
            "profile_filled_count": profile_filled_count,
            "profile_total_fields": 4,
            "profile_details": {
                "phone_number": prof.phone_number if prof else None,
                "personal_email": prof.personal_email if prof else None,
                "current_address": prof.current_address if prof else None,
                "blood_group": prof.blood_group if prof else None,
            },
            "emergency_contacts": contacts,
            "required_categories": REQUIRED_DOC_CATEGORIES,
            "uploaded_categories": uploaded_cats,
            "missing_required_categories": missing_required,
            "docs_total": len(docs),
            "docs_pending": pending_docs,
            "docs_verified": verified_docs,
            "docs_rejected": rejected_docs,
            "documents": [_serialize_doc(d) for d in docs],
        })

    return {"summary": counts, "employees": rows}
