"""Official Letterhead Templates & Employee/Intern Letter Generation APIs."""
import io
import json
import os
import re
import uuid
from datetime import date, datetime, timezone
from typing import Optional

from docx import Document as DocxDocument
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    AuditLog,
    Candidate,
    DocumentTemplate,
    Employee,
    EmployeeProfileDetail,
    ExitCase,
    GeneratedDocument,
    Notification,
    User,
)
from app.rbac import require_permission
from app.routers.auth import get_client_ip
from app.routers.me import _require_linked_employee
from app.services.object_storage import (
    delete_storage_ref,
    materialize_storage_ref,
    read_storage_ref,
    storage_ref_exists,
    write_storage_object,
)
from app.services.letter_service import (
    ALLOWED_DOCUMENT_TYPES,
    ALLOWED_PLACEHOLDERS,
    generated_letters_root,
    get_signature_by_id,
    list_authority_signatures,
    render_letter_bytes,
    render_letter_from_template,
    save_authority_signature,
    validate_and_store_template,
)
from app.services.letter_templates_catalog import (
    BUILTIN_TEMPLATES,
    FIELD_LABELS,
    LETTER_TYPE_LABELS,
    get_template_placeholders,
)

router = APIRouter(tags=["Letters & Templates"])


class OfferLetterDraftRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    document_type: str = "OFFER_LETTER"  # OFFER_LETTER or INTERNSHIP_OFFER_LETTER
    employee_id: Optional[str] = None
    candidate_id: Optional[int] = None
    designation: Optional[str] = None
    department: Optional[str] = None
    joining_date: Optional[date] = None
    internship_duration: Optional[str] = None
    authorized_signatory: str = "HR Department"
    remarks: Optional[str] = None


class LetterDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    authorized_signatory: Optional[str] = None
    remarks: Optional[str] = None


class ExitLetterDraftRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    document_type: str  # EXPERIENCE_LETTER or RELIEVING_LETTER
    employee_id: str
    last_working_date: date
    exit_verified: bool = False
    authorized_signatory: str = "HR Department"
    remarks: Optional[str] = None


class LorDraftRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    employee_id: str
    referee_name: str
    referee_approved: bool = False
    recommendation_text: str
    authorized_signatory: str = "HR Department"
    remarks: Optional[str] = None


class EmploymentLetterDraftRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    document_type: str  # APPOINTMENT_LETTER, PROBATION_LETTER, CONFIRMATION_LETTER
    employee_id: str
    authorized_signatory: str = "HR Department"
    remarks: Optional[str] = None


def _serialize_template(t: DocumentTemplate) -> dict:
    return {
        "id": t.id,
        "name": t.name,
        "document_type": t.document_type,
        "target_audience": t.target_audience,
        "version": t.version,
        "original_filename": t.original_filename,
        "sha256_checksum": t.sha256_checksum,
        "detected_placeholders": json.loads(t.detected_placeholders) if t.detected_placeholders else [],
        "is_active": t.is_active,
        "created_at": t.created_at.isoformat(),
    }


def _serialize_letter(g: GeneratedDocument) -> dict:
    return {
        "id": g.id,
        "document_number": g.document_number,
        "document_type": g.document_type,
        "template_id": g.template_id,
        "template_version": g.template_version,
        "employee_id": g.employee_id,
        "candidate_id": g.candidate_id,
        "recipient_name": g.recipient_name,
        "recipient_email": g.recipient_email,
        "status": g.status,
        "placeholder_values": json.loads(g.placeholder_values) if g.placeholder_values else {},
        "sha256_checksum": g.sha256_checksum,
        "authorized_signatory": g.authorized_signatory,
        "referee_name": g.referee_name,
        "remarks": g.remarks,
        "issued_at": g.issued_at.isoformat() if g.issued_at else None,
        "revoked_at": g.revoked_at.isoformat() if g.revoked_at else None,
        "created_at": g.created_at.isoformat(),
    }


def _serve_issued_letter(doc: GeneratedDocument) -> Response:
    if doc.status != "ISSUED" or not doc.storage_path:
        raise HTTPException(status_code=400, detail="Only approved and issued letters can be downloaded.")
    try:
        content = read_storage_ref(doc.storage_path, allowed_local_root=settings.STORAGE_DIR)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Generated letter file not found in persistent storage.") from exc
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", f"{doc.document_number}_{doc.document_type}.docx")
    return Response(
        content=content,
        media_type=doc.mime_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


# --- Letterhead Templates ---
@router.get("/api/hr/document-templates/placeholders")
def list_allowed_placeholders(
    current_user: User = Depends(require_permission("employee.read.all")),
):
    return {"allowed_placeholders": sorted(ALLOWED_PLACEHOLDERS)}


@router.get("/api/hr/document-templates")
def list_document_templates(
    document_type: Optional[str] = Query(None),
    current_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    from sqlalchemy import or_

    q = db.query(DocumentTemplate).filter(
        or_(
            DocumentTemplate.description.is_(None),
            ~DocumentTemplate.description.startswith("[ARCHIVED]"),
        )
    )
    if document_type and document_type != "ALL":
        q = q.filter(DocumentTemplate.document_type == document_type.upper())
    rows = q.order_by(DocumentTemplate.document_type.asc(), DocumentTemplate.version.desc()).all()
    return [_serialize_template(t) for t in rows]


@router.post("/api/hr/document-templates/upload", status_code=status.HTTP_201_CREATED)
def upload_letterhead_template(
    request: Request,
    name: str = Form(...),
    document_type: str = Form(...),
    target_audience: str = Form("BOTH"),
    activate_immediately: bool = Form(False),
    file: UploadFile = File(...),
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    dtype = document_type.strip().upper()
    if dtype not in ALLOWED_DOCUMENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported document_type. Allowed: {', '.join(sorted(ALLOWED_DOCUMENT_TYPES))}",
        )
    audience = target_audience.strip().upper()
    if audience not in {"EMPLOYEE", "INTERN", "BOTH"}:
        raise HTTPException(status_code=400, detail="target_audience must be EMPLOYEE, INTERN, or BOTH")

    orig_name, stored_name, storage_path, checksum, placeholders = validate_and_store_template(file, dtype)

    # Restore matching template rows whose file disappeared from legacy local disk (exact SHA-256 match)
    matching_records = (
        db.query(DocumentTemplate)
        .filter(
            DocumentTemplate.document_type == dtype,
            DocumentTemplate.sha256_checksum == checksum,
            or_(
                DocumentTemplate.description.is_(None),
                ~DocumentTemplate.description.startswith("[ARCHIVED]"),
            ),
        )
        .order_by(DocumentTemplate.version.desc())
        .all()
    )
    missing_records = [row for row in matching_records if not storage_ref_exists(row.storage_path)]
    if missing_records:
        file.file.seek(0)
        source_bytes = file.file.read()
        if activate_immediately:
            db.query(DocumentTemplate).filter(
                DocumentTemplate.document_type == dtype,
                DocumentTemplate.is_active.is_(True),
            ).update({DocumentTemplate.is_active: False}, synchronize_session=False)

        restored_rows = []
        for idx, row in enumerate(missing_records):
            if idx == 0:
                row_stored_name, row_storage_ref = stored_name, storage_path
            else:
                row_stored_name = f"tpl_{dtype.lower()}_{uuid.uuid4().hex}.docx"
                row_storage_ref = write_storage_object(
                    source_bytes,
                    f"hrms/letter_templates/{row_stored_name}",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            row.name = name.strip()
            row.target_audience = audience
            row.original_filename = orig_name
            row.stored_filename = row_stored_name
            row.storage_path = row_storage_ref
            if activate_immediately:
                row.is_active = idx == 0
                if idx == 0:
                    row.approved_by_user_id = hr_user.id
            db.add(
                AuditLog(
                    actor=hr_user.username,
                    actor_role=hr_user.role,
                    action="LETTER_TEMPLATE_RESTORED",
                    entity_type="DOCUMENT_TEMPLATE",
                    entity_id=str(row.id),
                    after_values=json.dumps({"document_type": dtype, "version": row.version, "is_active": row.is_active}),
                    reason=f"Restored missing {dtype} letterhead template v{row.version} to Neon Object Storage",
                    ip_address=get_client_ip(request),
                )
            )
            restored_rows.append(row)
        db.commit()
        for row in restored_rows:
            db.refresh(row)
        return _serialize_template(restored_rows[0])

    latest = (
        db.query(DocumentTemplate)
        .filter(DocumentTemplate.document_type == dtype)
        .order_by(DocumentTemplate.version.desc())
        .first()
    )
    next_version = (latest.version + 1) if latest else 1

    if activate_immediately:
        db.query(DocumentTemplate).filter(
            DocumentTemplate.document_type == dtype,
            DocumentTemplate.is_active.is_(True),
        ).update({DocumentTemplate.is_active: False}, synchronize_session=False)

    tpl = DocumentTemplate(
        name=name.strip(),
        document_type=dtype,
        target_audience=audience,
        version=next_version,
        original_filename=orig_name,
        stored_filename=stored_name,
        storage_path=storage_path,
        sha256_checksum=checksum,
        detected_placeholders=json.dumps(placeholders),
        is_active=bool(activate_immediately),
        uploaded_by_user_id=hr_user.id,
        approved_by_user_id=hr_user.id if activate_immediately else None,
    )
    db.add(tpl)
    db.flush()
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_TEMPLATE_UPLOADED",
            entity_type="DOCUMENT_TEMPLATE",
            entity_id=str(tpl.id),
            after_values=json.dumps({"document_type": dtype, "version": next_version, "is_active": tpl.is_active}),
            reason=f"Uploaded {dtype} letterhead template v{next_version}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    db.refresh(tpl)
    return _serialize_template(tpl)


@router.post("/api/hr/document-templates/{template_id}/activate")
def activate_letterhead_template(
    template_id: int,
    request: Request,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")
    if not storage_ref_exists(tpl.storage_path):
        raise HTTPException(
            status_code=404,
            detail="Letterhead template file is missing from persistent storage. Re-upload the original DOCX to restore this template version.",
        )

    db.query(DocumentTemplate).filter(
        DocumentTemplate.document_type == tpl.document_type,
        DocumentTemplate.id != tpl.id,
        DocumentTemplate.is_active.is_(True),
    ).update({DocumentTemplate.is_active: False}, synchronize_session=False)

    tpl.is_active = True
    tpl.approved_by_user_id = hr_user.id
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_TEMPLATE_ACTIVATED",
            entity_type="DOCUMENT_TEMPLATE",
            entity_id=str(tpl.id),
            reason=f"Activated {tpl.document_type} template v{tpl.version}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    db.refresh(tpl)
    return _serialize_template(tpl)


@router.delete("/api/hr/document-templates/{template_id}")
def delete_letterhead_template(
    template_id: int,
    request: Request,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    """Remove an uploaded letterhead template (archives safely if already used by issued letters)."""
    import os
    from app.models import DocumentTemplateField

    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")

    ref_count = db.query(GeneratedDocument).filter(GeneratedDocument.template_id == tpl.id).count()
    tpl_name = tpl.name
    tpl_type = tpl.document_type
    tpl_ver = tpl.version

    object_to_delete = None
    if ref_count > 0:
        tpl.is_active = False
        tpl.description = f"[ARCHIVED] {tpl.description or ''}".strip()
        action_detail = f"Archived {tpl_type} template '{tpl_name}' v{tpl_ver} (referenced by {ref_count} generated document(s))"
    else:
        object_to_delete = tpl.storage_path
        db.query(DocumentTemplateField).filter(DocumentTemplateField.template_id == tpl.id).delete(synchronize_session=False)
        db.delete(tpl)
        action_detail = f"Deleted {tpl_type} template '{tpl_name}' v{tpl_ver}"

    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_TEMPLATE_REMOVED",
            entity_type="DOCUMENT_TEMPLATE",
            entity_id=str(template_id),
            reason=action_detail,
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    if object_to_delete:
        delete_storage_ref(object_to_delete)
    return {"message": action_detail, "archived": ref_count > 0, "id": template_id}


@router.get("/api/hr/document-templates/{template_id}/preview")
def preview_letterhead_template(
    template_id: int,
    current_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    """Preview an uploaded Word letterhead template's text lines and detected placeholders."""
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")
    if not storage_ref_exists(tpl.storage_path):
        raise HTTPException(
            status_code=404,
            detail="Letterhead template file not found in persistent storage. Re-upload the original DOCX to restore it.",
        )

    lines: list[str] = []
    with materialize_storage_ref(tpl.storage_path, suffix=".docx") as local_path:
        doc = DocxDocument(local_path)
        for p in doc.paragraphs:
            if p.text.strip():
                lines.append(p.text.strip())
        for tbl in doc.tables:
            for row in tbl.rows:
                vals = [c.text.strip() for c in row.cells if c.text.strip()]
                if vals:
                    lines.append(" | ".join(vals))

    return {
        **_serialize_template(tpl),
        "preview_lines": lines,
    }


# --- Offer & Internship Offer Letters ---
@router.get("/api/hr/letters")
def list_generated_letters(
    document_type: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None),
    current_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    q = db.query(GeneratedDocument)
    if document_type and document_type != "ALL":
        q = q.filter(GeneratedDocument.document_type == document_type.upper())
    if status_filter and status_filter != "ALL":
        q = q.filter(GeneratedDocument.status == status_filter.upper())
    rows = q.order_by(GeneratedDocument.created_at.desc()).all()
    return [_serialize_letter(r) for r in rows]


@router.post("/api/hr/letters/offer", status_code=status.HTTP_201_CREATED)
def create_offer_letter_draft(
    payload: OfferLetterDraftRequest,
    request: Request,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    dtype = payload.document_type.strip().upper()
    if dtype not in {"OFFER_LETTER", "INTERNSHIP_OFFER_LETTER"}:
        raise HTTPException(status_code=400, detail="document_type must be OFFER_LETTER or INTERNSHIP_OFFER_LETTER.")
    if not payload.employee_id and not payload.candidate_id:
        raise HTTPException(status_code=400, detail="Either employee_id or candidate_id is required.")

    tpl = (
        db.query(DocumentTemplate)
        .filter(DocumentTemplate.document_type == dtype, DocumentTemplate.is_active.is_(True))
        .order_by(DocumentTemplate.version.desc())
        .first()
    )
    if not tpl:
        raise HTTPException(
            status_code=400,
            detail=f"No active uploaded letterhead template found for {dtype}. Please upload and activate one first.",
        )

    emp = db.query(Employee).filter(Employee.employee_id == payload.employee_id).first() if payload.employee_id else None
    cand = db.query(Candidate).filter(Candidate.id == payload.candidate_id).first() if payload.candidate_id else None
    if payload.employee_id and not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")
    if payload.candidate_id and not cand:
        raise HTTPException(status_code=404, detail="Candidate not found.")

    recipient_name = emp.name if emp else cand.full_name
    recipient_email = emp.work_email if emp else cand.email
    designation = payload.designation or (emp.designation if emp else "Associate")
    department = payload.department or (emp.department if emp else "Operations")
    joining_dt = payload.joining_date or (emp.date_of_joining if emp else date.today())
    emp_type = "INTERN" if dtype == "INTERNSHIP_OFFER_LETTER" else (emp.employment_status if emp else "FULL_TIME")

    prefix = "INT-OFR" if dtype == "INTERNSHIP_OFFER_LETTER" else "EMP-OFR"
    doc_number = f"EXP-{prefix}-{date.today().year}-{uuid.uuid4().hex[:6].upper()}"

    values = {
        "employee_name": recipient_name,
        "employee_id": emp.employee_id if emp else f"CAND-{cand.id}",
        "designation": designation,
        "department": department,
        "joining_date": joining_dt.isoformat(),
        "last_working_date": "",
        "employment_type": emp_type,
        "letter_date": date.today().isoformat(),
        "document_number": doc_number,
        "authorized_signatory": payload.authorized_signatory,
        "company_name": settings.COMPANY_NAME,
        "work_email": recipient_email or "",
        "internship_duration": payload.internship_duration or "",
        "recommendation_text": "",
        "referee_name": "",
    }

    doc = GeneratedDocument(
        document_number=doc_number,
        document_type=dtype,
        template_id=tpl.id,
        template_version=tpl.version,
        employee_id=emp.employee_id if emp else None,
        candidate_id=cand.id if cand else None,
        recipient_name=recipient_name,
        recipient_email=recipient_email,
        status="DRAFT",
        placeholder_values=json.dumps(values),
        authorized_signatory=payload.authorized_signatory,
        remarks=payload.remarks,
        created_by_user_id=hr_user.id,
    )
    db.add(doc)
    db.flush()
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_DRAFT_CREATED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            reason=f"Created {dtype} draft {doc_number} using template v{tpl.version}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    db.refresh(doc)
    return _serialize_letter(doc)


@router.post("/api/hr/letters/exit-letter", status_code=status.HTTP_201_CREATED)
def create_exit_letter_draft(
    payload: ExitLetterDraftRequest,
    request: Request,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    """Create an Experience Letter or Relieving Letter draft after verifying exit & employment dates."""
    dtype = payload.document_type.strip().upper()
    if dtype not in {"EXPERIENCE_LETTER", "RELIEVING_LETTER"}:
        raise HTTPException(status_code=400, detail="document_type must be EXPERIENCE_LETTER or RELIEVING_LETTER.")
    if not payload.exit_verified:
        raise HTTPException(
            status_code=400,
            detail="Exit workflow verification (exit_verified=true) is required before drafting an experience or relieving letter.",
        )

    emp = db.query(Employee).filter(Employee.employee_id == payload.employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")
    if emp.date_of_joining and payload.last_working_date < emp.date_of_joining:
        raise HTTPException(status_code=400, detail="last_working_date cannot be earlier than date_of_joining.")

    tpl = (
        db.query(DocumentTemplate)
        .filter(DocumentTemplate.document_type == dtype, DocumentTemplate.is_active.is_(True))
        .order_by(DocumentTemplate.version.desc())
        .first()
    )
    if not tpl:
        raise HTTPException(
            status_code=400,
            detail=f"No active uploaded letterhead template found for {dtype}. Please upload and activate one first.",
        )

    prefix = "EXP" if dtype == "EXPERIENCE_LETTER" else "REL"
    doc_number = f"EXP-{prefix}-{date.today().year}-{uuid.uuid4().hex[:6].upper()}"

    values = {
        "employee_name": emp.name,
        "employee_id": emp.employee_id,
        "designation": emp.designation,
        "department": emp.department,
        "joining_date": emp.date_of_joining.isoformat() if emp.date_of_joining else "",
        "last_working_date": payload.last_working_date.isoformat(),
        "employment_type": emp.employment_status,
        "letter_date": date.today().isoformat(),
        "document_number": doc_number,
        "authorized_signatory": payload.authorized_signatory,
        "company_name": settings.COMPANY_NAME,
        "work_email": emp.work_email or "",
        "internship_duration": "",
        "recommendation_text": "",
        "referee_name": "",
    }

    doc = GeneratedDocument(
        document_number=doc_number,
        document_type=dtype,
        template_id=tpl.id,
        template_version=tpl.version,
        employee_id=emp.employee_id,
        recipient_name=emp.name,
        recipient_email=emp.work_email,
        status="DRAFT",
        placeholder_values=json.dumps(values),
        authorized_signatory=payload.authorized_signatory,
        remarks=payload.remarks,
        created_by_user_id=hr_user.id,
    )
    db.add(doc)
    db.flush()
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="EXIT_LETTER_DRAFT_CREATED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            reason=f"Created exit-verified {dtype} draft {doc_number} for {emp.employee_id}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    db.refresh(doc)
    return _serialize_letter(doc)


@router.post("/api/hr/letters/lor", status_code=status.HTTP_201_CREATED)
def create_lor_draft(
    payload: LorDraftRequest,
    request: Request,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    """Create an optional Letter of Recommendation (LOR) draft requiring designated referee approval."""
    if not payload.referee_approved:
        raise HTTPException(
            status_code=400,
            detail="Designated referee approval (referee_approved=true) is required before drafting an LOR.",
        )
    clean_referee = (payload.referee_name or "").strip()
    clean_text = (payload.recommendation_text or "").strip()
    if not clean_referee:
        raise HTTPException(status_code=400, detail="Designated referee_name is required for an LOR.")
    if len(clean_text) < 20:
        raise HTTPException(
            status_code=400,
            detail="Person-specific recommendation_text (at least 20 characters) is required for an LOR.",
        )

    emp = db.query(Employee).filter(Employee.employee_id == payload.employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")

    tpl = (
        db.query(DocumentTemplate)
        .filter(DocumentTemplate.document_type == "LOR", DocumentTemplate.is_active.is_(True))
        .order_by(DocumentTemplate.version.desc())
        .first()
    )
    if not tpl:
        raise HTTPException(
            status_code=400,
            detail="No active uploaded letterhead template found for LOR. Please upload and activate one first.",
        )

    doc_number = f"EXP-LOR-{date.today().year}-{uuid.uuid4().hex[:6].upper()}"
    values = {
        "employee_name": emp.name,
        "employee_id": emp.employee_id,
        "designation": emp.designation,
        "department": emp.department,
        "joining_date": emp.date_of_joining.isoformat() if emp.date_of_joining else "",
        "last_working_date": emp.date_of_exit.isoformat() if emp.date_of_exit else "",
        "employment_type": emp.employment_status,
        "letter_date": date.today().isoformat(),
        "document_number": doc_number,
        "authorized_signatory": payload.authorized_signatory,
        "company_name": settings.COMPANY_NAME,
        "work_email": emp.work_email or "",
        "internship_duration": "",
        "recommendation_text": clean_text,
        "referee_name": clean_referee,
    }

    doc = GeneratedDocument(
        document_number=doc_number,
        document_type="LOR",
        template_id=tpl.id,
        template_version=tpl.version,
        employee_id=emp.employee_id,
        recipient_name=emp.name,
        recipient_email=emp.work_email,
        status="DRAFT",
        placeholder_values=json.dumps(values),
        authorized_signatory=payload.authorized_signatory,
        referee_name=clean_referee,
        remarks=payload.remarks,
        created_by_user_id=hr_user.id,
    )
    db.add(doc)
    db.flush()
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LOR_DRAFT_CREATED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            reason=f"Created referee-approved LOR draft {doc_number} (referee: {clean_referee})",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    db.refresh(doc)
    return _serialize_letter(doc)


@router.post("/api/hr/letters/employment-letter", status_code=status.HTTP_201_CREATED)
def create_employment_letter_draft(
    payload: EmploymentLetterDraftRequest,
    request: Request,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    """Create Appointment, Probation, or Confirmation letter draft from active letterhead template."""
    dtype = payload.document_type.strip().upper()
    if dtype not in {"APPOINTMENT_LETTER", "PROBATION_LETTER", "CONFIRMATION_LETTER"}:
        raise HTTPException(
            status_code=400,
            detail="document_type must be APPOINTMENT_LETTER, PROBATION_LETTER, or CONFIRMATION_LETTER.",
        )

    emp = db.query(Employee).filter(Employee.employee_id == payload.employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")

    tpl = (
        db.query(DocumentTemplate)
        .filter(DocumentTemplate.document_type == dtype, DocumentTemplate.is_active.is_(True))
        .order_by(DocumentTemplate.version.desc())
        .first()
    )
    if not tpl:
        raise HTTPException(
            status_code=400,
            detail=f"No active uploaded letterhead template found for {dtype}.",
        )

    doc_number = f"EXP-{dtype[:3]}-{date.today().year}-{uuid.uuid4().hex[:6].upper()}"
    values = {
        "employee_name": emp.name,
        "employee_id": emp.employee_id,
        "designation": emp.designation,
        "department": emp.department,
        "joining_date": emp.date_of_joining.isoformat() if emp.date_of_joining else "",
        "last_working_date": "",
        "employment_type": emp.employment_status,
        "letter_date": date.today().isoformat(),
        "document_number": doc_number,
        "authorized_signatory": payload.authorized_signatory,
        "company_name": settings.COMPANY_NAME,
        "work_email": emp.work_email or "",
        "internship_duration": "",
        "recommendation_text": "",
        "referee_name": "",
    }

    doc = GeneratedDocument(
        document_number=doc_number,
        document_type=dtype,
        template_id=tpl.id,
        template_version=tpl.version,
        employee_id=emp.employee_id,
        recipient_name=emp.name,
        recipient_email=emp.work_email,
        status="DRAFT",
        placeholder_values=json.dumps(values),
        authorized_signatory=payload.authorized_signatory,
        remarks=payload.remarks,
        created_by_user_id=hr_user.id,
    )
    db.add(doc)
    db.flush()
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_DRAFT_CREATED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            reason=f"Created {dtype} draft {doc_number} for {emp.employee_id}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    db.refresh(doc)
    return _serialize_letter(doc)


@router.post("/api/hr/letters/{letter_id}/approve-issue")
def approve_and_issue_letter(
    letter_id: int,
    payload: LetterDecisionRequest,
    request: Request,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == letter_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Letter record not found.")
    if doc.status == "ISSUED":
        return _serialize_letter(doc)
    if doc.status == "REVOKED":
        raise HTTPException(status_code=400, detail="Cannot issue a revoked letter. Create a new version instead.")

    # Security: prevent an employee from issuing an official letter to themselves
    if doc.employee_id:
        emp = db.query(Employee).filter(Employee.employee_id == doc.employee_id).first()
        if emp and emp.user_id == hr_user.id:
            raise HTTPException(status_code=403, detail="You cannot approve or issue an official letter to yourself.")

    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == doc.template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Associated letterhead template not found.")

    values = json.loads(doc.placeholder_values) if doc.placeholder_values else {}
    if payload.authorized_signatory:
        doc.authorized_signatory = payload.authorized_signatory.strip()
        values["authorized_signatory"] = doc.authorized_signatory
        values.setdefault("authorized_signatory_name", doc.authorized_signatory)
        doc.placeholder_values = json.dumps(values)

    sig_meta = get_signature_by_id(values.get("_signature_id"))
    sig_path = sig_meta["storage_path"] if sig_meta else None

    stored_name, storage_path, checksum = render_letter_from_template(
        template_path=tpl.storage_path,
        values=values,
        document_number=doc.document_number,
        document_type=doc.document_type,
        signature_path=sig_path,
    )

    now = datetime.now(timezone.utc)
    doc.stored_filename = stored_name
    doc.storage_path = storage_path
    doc.mime_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    doc.sha256_checksum = checksum
    doc.status = "ISSUED"
    doc.approved_by_user_id = hr_user.id
    doc.issued_at = now
    if payload.remarks:
        doc.remarks = payload.remarks

    # Auto-link employee_id by work_email if letter was drafted for a candidate who is now an employee
    target_emp_id = doc.employee_id
    if not target_emp_id and doc.recipient_email:
        matched_emp = (
            db.query(Employee)
            .filter(func.lower(Employee.work_email) == doc.recipient_email.strip().lower())
            .first()
        )
        if matched_emp:
            doc.employee_id = matched_emp.employee_id
            target_emp_id = matched_emp.employee_id

    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_ISSUED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            after_values=json.dumps({"document_number": doc.document_number, "sha256": checksum}),
            reason=f"Approved and issued {doc.document_type} ({doc.document_number})",
            ip_address=get_client_ip(request),
        )
    )
    if target_emp_id:
        db.add(
            Notification(
                recipient_role="EMPLOYEE",
                recipient_id=target_emp_id,
                event_type="LETTER_ISSUED",
                title=f"Official Letter Issued: {doc.document_type.replace('_', ' ').title()}",
                message=f"HR has issued your {doc.document_type.replace('_', ' ')} ({doc.document_number}). You can view and download it from My Profile or My Documents.",
                related_entity_type="GENERATED_DOCUMENT",
                related_entity_id=str(doc.id),
            )
        )
    db.commit()
    db.refresh(doc)
    return _serialize_letter(doc)


def _render_preview_docx_bytes(doc: GeneratedDocument, tpl: DocumentTemplate) -> tuple[bytes, list[str]]:
    values = json.loads(doc.placeholder_values) if doc.placeholder_values else {}
    values.setdefault("document_number", doc.document_number)
    values.setdefault("reference_number", doc.document_number)
    values.setdefault("recipient_name", doc.recipient_name)
    values.setdefault("employee_name", doc.recipient_name)
    values.setdefault("issue_date", date.today().isoformat())
    sig_meta = get_signature_by_id(values.get("_signature_id"))
    sig_path = sig_meta["storage_path"] if sig_meta else None
    return render_letter_bytes(
        template_path=tpl.storage_path,
        values=values,
        document_type=doc.document_type,
        signature_path=sig_path,
    )


@router.get("/api/hr/letters/{letter_id}/preview")
def preview_letter_draft(
    letter_id: int,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    """Preview full rendered letter content (for DRAFT review before Approve & Send, or ISSUED letters)."""
    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == letter_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Letter record not found.")
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == doc.template_id).first()
    if not tpl or not storage_ref_exists(tpl.storage_path):
        raise HTTPException(
            status_code=404,
            detail="Associated letterhead template file not found in persistent storage. Re-upload the original DOCX to restore this version.",
        )

    _, rendered_lines = _render_preview_docx_bytes(doc, tpl)
    values = json.loads(doc.placeholder_values) if doc.placeholder_values else {}
    return {
        **_serialize_letter(doc),
        "template_name": tpl.name,
        "placeholder_values": values,
        "rendered_lines": rendered_lines,
    }


@router.get("/api/hr/letters/{letter_id}/preview-docx")
def download_letter_draft_preview_docx(
    letter_id: int,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    """Download a rendered preview DOCX of a DRAFT letter for HR/Super Admin review prior to approval."""
    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == letter_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Letter record not found.")
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == doc.template_id).first()
    if not tpl or not storage_ref_exists(tpl.storage_path):
        raise HTTPException(
            status_code=404,
            detail="Associated letterhead template file not found in persistent storage. Re-upload the original DOCX to restore this version.",
        )

    raw_bytes, _ = _render_preview_docx_bytes(doc, tpl)
    safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', f"DRAFT_PREVIEW_{doc.document_number}.docx")
    return Response(
        content=raw_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@router.post("/api/hr/letters/{letter_id}/revoke")
def revoke_letter(
    letter_id: int,
    payload: LetterDecisionRequest,
    request: Request,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == letter_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Letter record not found.")
    doc.status = "REVOKED"
    doc.revoked_at = datetime.now(timezone.utc)
    if payload.remarks:
        doc.remarks = payload.remarks
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_REVOKED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            reason=payload.remarks or f"Revoked {doc.document_number}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    db.refresh(doc)
    return _serialize_letter(doc)


@router.delete("/api/hr/letters/{letter_id}")
def delete_generated_letter(
    letter_id: int,
    request: Request,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    """Remove a generated/draft/revoked letter record and its stored files."""
    from app.models import DocumentAuditLog

    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == letter_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Letter record not found.")

    doc_num = doc.document_number
    doc_type = doc.document_type
    doc_status = doc.status
    paths = list(dict.fromkeys(
        p for p in (
            doc.storage_path,
            getattr(doc, "docx_storage_path", None),
            getattr(doc, "pdf_storage_path", None),
        ) if p
    ))

    db.query(DocumentAuditLog).filter(DocumentAuditLog.document_id == doc.id).delete(synchronize_session=False)
    db.delete(doc)
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_REMOVED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(letter_id),
            reason=f"Removed {doc_status} {doc_type} ({doc_num})",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    for p in paths:
        delete_storage_ref(p)
    return {"message": f"Removed letter {doc_num}.", "id": letter_id}


@router.get("/api/hr/letters/{letter_id}/download")
def hr_download_letter(
    letter_id: int,
    request: Request,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == letter_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Letter record not found.")
    response = _serve_issued_letter(doc)
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="HR_LETTER_DOWNLOADED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            reason=f"HR downloaded issued letter {doc.document_number}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    return response


# --- Employee Self-Service Issued Letters ---
@router.get("/api/me/letters")
def list_my_issued_letters(
    current_user: User = Depends(require_permission("document.read.self")),
    db: Session = Depends(get_db),
):
    emp = _require_linked_employee(current_user, db)
    norm_email = (emp.work_email or "").strip().lower()
    rows = (
        db.query(GeneratedDocument)
        .filter(
            GeneratedDocument.status == "ISSUED",
            or_(
                GeneratedDocument.employee_id == emp.employee_id,
                func.lower(GeneratedDocument.recipient_email) == norm_email,
            ),
        )
        .order_by(GeneratedDocument.issued_at.desc())
        .all()
    )
    return [_serialize_letter(r) for r in rows]


@router.get("/api/me/letters/{letter_id}/download")
def download_my_issued_letter(
    letter_id: int,
    request: Request,
    current_user: User = Depends(require_permission("document.read.self")),
    db: Session = Depends(get_db),
):
    emp = _require_linked_employee(current_user, db)
    norm_email = (emp.work_email or "").strip().lower()
    doc = (
        db.query(GeneratedDocument)
        .filter(
            GeneratedDocument.id == letter_id,
            GeneratedDocument.status == "ISSUED",
            or_(
                GeneratedDocument.employee_id == emp.employee_id,
                func.lower(GeneratedDocument.recipient_email) == norm_email,
            ),
        )
        .first()
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Issued letter not found.")
    response = _serve_issued_letter(doc)
    db.add(
        AuditLog(
            actor=current_user.username,
            actor_role=current_user.role,
            action="EMPLOYEE_LETTER_DOWNLOADED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            reason=f"Employee downloaded issued letter {doc.document_number}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    return response


# --- Built-in 13-Letter Catalog, Profile Auto-Fill, Authority Signatures & Unified Draft Generator ---
class UnifiedLetterDraftRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    document_type: str
    employee_id: Optional[str] = None
    candidate_id: Optional[int] = None
    template_id: Optional[int] = None
    signature_id: Optional[str] = None
    fields: dict = {}
    remarks: Optional[str] = None


def _compute_duration_str(start: Optional[date], end: Optional[date]) -> str:
    if not start or not end or end < start:
        return ""
    total_days = (end - start).days
    years, rem = divmod(total_days, 365)
    months = rem // 30
    parts = []
    if years:
        parts.append(f"{years} year(s)")
    if months:
        parts.append(f"{months} month(s)")
    if not parts:
        parts.append(f"{max(1, total_days)} day(s)")
    return " ".join(parts)


@router.get("/api/hr/letters/catalog")
def get_letter_catalog(
    hr_user: User = Depends(require_permission("employee.read.all")),
):
    """Return all 13 built-in official letter types + universal letterhead option."""
    return {
        "letter_types": [
            {"code": code, "label": LETTER_TYPE_LABELS[code]}
            for code in BUILTIN_TEMPLATES.keys()
        ],
        "template_types": [
            {"code": code, "label": label}
            for code, label in LETTER_TYPE_LABELS.items()
        ],
    }


@router.get("/api/hr/letters/signatures")
def get_authority_signatures(
    hr_user: User = Depends(require_permission("employee.read.all")),
):
    return [
        {
            "id": s["id"],
            "signatory_name": s["signatory_name"],
            "signatory_designation": s["signatory_designation"],
            "original_filename": s["original_filename"],
        }
        for s in list_authority_signatures()
    ]


@router.post("/api/hr/letters/signatures", status_code=status.HTTP_201_CREATED)
def upload_authority_signature(
    request: Request,
    signatory_name: str = Form(...),
    signatory_designation: str = Form(...),
    file: UploadFile = File(...),
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    if not signatory_name.strip():
        raise HTTPException(status_code=400, detail="Signatory name is required.")
    rec = save_authority_signature(file, signatory_name, signatory_designation)
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="AUTHORITY_SIGNATURE_UPLOADED",
            entity_type="LETTER_SIGNATURE",
            entity_id=rec["id"],
            reason=f"Uploaded signature for {rec['signatory_name']} ({rec['signatory_designation']})",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    return rec


@router.get("/api/hr/letters/prefill")
def prefill_letter_fields(
    document_type: str = Query(...),
    employee_id: Optional[str] = Query(None),
    candidate_id: Optional[int] = Query(None),
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    """Auto-extract all available employee/profile/exit/company fields and return missing fields for HR to fill."""
    dtype = document_type.strip().upper()
    if dtype not in BUILTIN_TEMPLATES:
        raise HTTPException(status_code=400, detail=f"Unsupported letter type: {dtype}")

    today_str = date.today().isoformat()
    ref_preview = f"EXP-{dtype[:4]}-{date.today().year}-AUTO"
    auto: dict[str, str] = {
        "company_legal_name": settings.COMPANY_NAME,
        "company_name": settings.COMPANY_NAME,
        "company_address": "",
        "company_website": "www.expandit.co.in",
        "company_email": "info@expandit.com",
        "company_contact_number": "+91 77605 04707",
        "reference_number": ref_preview,
        "document_number": ref_preview,
        "certificate_number": ref_preview,
        "issue_date": today_str,
        "agreement_date": today_str,
        "stipend_period": "month",
        "clearance_status_statement": "All assigned company assets, access credentials, and handover formalities have been cleared.",
    }

    if employee_id:
        emp = db.query(Employee).filter(Employee.employee_id == employee_id).first()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found.")
        prof = db.query(EmployeeProfileDetail).filter(EmployeeProfileDetail.employee_id == employee_id).first()
        exit_case = (
            db.query(ExitCase)
            .filter(ExitCase.employee_id == employee_id)
            .order_by(ExitCase.created_at.desc())
            .first()
        )
        mgr_name = ""
        if emp.manager_employee_id:
            mgr_emp = db.query(Employee).filter(Employee.employee_id == emp.manager_employee_id).first()
            if mgr_emp:
                mgr_name = mgr_emp.name

        addr = ""
        if prof:
            addr = (prof.current_address or prof.permanent_address or "").strip()

        doj_str = emp.date_of_joining.isoformat() if emp.date_of_joining else ""
        lwd_date = emp.date_of_exit or (exit_case.last_working_date if exit_case else None)
        lwd_str = lwd_date.isoformat() if lwd_date else ""
        resig_str = exit_case.resignation_date.isoformat() if (exit_case and exit_case.resignation_date) else ""

        auto.update({
            "employee_name": emp.name,
            "intern_name": emp.name,
            "employee_id": emp.employee_id,
            "designation": emp.designation or "",
            "internship_role": emp.designation or "",
            "previous_designation": emp.designation or "",
            "department": emp.department or "",
            "previous_department": emp.department or "",
            "new_department": emp.department or "",
            "employment_type": emp.employment_status or "FULL_TIME",
            "joining_date": doj_str,
            "start_date": doj_str,
            "probation_start_date": doj_str,
            "candidate_email": emp.work_email or "",
            "intern_email": emp.work_email or "",
            "work_email": emp.work_email or "",
            "employee_address": addr,
            "candidate_address": addr,
            "intern_address": addr,
            "reporting_manager": mgr_name,
            "new_reporting_manager": mgr_name,
            "supervisor_name": mgr_name,
            "last_working_date": lwd_str,
            "end_date": lwd_str,
            "internship_end_date": lwd_str,
            "resignation_date": resig_str,
            "employment_duration": _compute_duration_str(emp.date_of_joining, lwd_date),
            "internship_duration": _compute_duration_str(emp.date_of_joining, lwd_date),
            "duration": _compute_duration_str(emp.date_of_joining, lwd_date),
        })
    elif candidate_id:
        cand = db.query(Candidate).filter(Candidate.id == candidate_id).first()
        if not cand:
            raise HTTPException(status_code=404, detail="Candidate not found.")
        auto.update({
            "employee_name": cand.full_name,
            "intern_name": cand.full_name,
            "candidate_email": cand.email or "",
            "intern_email": cand.email or "",
        })

    # Pre-fill first available authority signature if uploaded
    sigs = list_authority_signatures()
    if sigs:
        auto.setdefault("authorized_signatory_name", sigs[0]["signatory_name"])
        auto.setdefault("authorized_signatory_designation", sigs[0]["signatory_designation"])
        auto.setdefault("signatory_name", sigs[0]["signatory_name"])
        auto.setdefault("signatory_designation", sigs[0]["signatory_designation"])

    # Prefer the ACTUAL detected placeholders of the active uploaded template for this type!
    active_tpl = (
        db.query(DocumentTemplate)
        .filter(DocumentTemplate.document_type == dtype, DocumentTemplate.is_active.is_(True))
        .order_by(DocumentTemplate.version.desc())
        .first()
    )
    tpl_placeholders: list[str] = []
    if active_tpl and active_tpl.detected_placeholders:
        try:
            tpl_placeholders = json.loads(active_tpl.detected_placeholders)
        except Exception:
            tpl_placeholders = []

    placeholders = tpl_placeholders if tpl_placeholders else get_template_placeholders(dtype)
    fields_out = []
    for key in placeholders:
        val = str(auto.get(key, "") or "")
        fields_out.append({
            "key": key,
            "label": FIELD_LABELS.get(key, key.replace("_", " ").title()),
            "value": val,
            "auto_filled": bool(val),
        })

    return {
        "document_type": dtype,
        "label": LETTER_TYPE_LABELS[dtype],
        "fields": fields_out,
    }


@router.post("/api/hr/letters/generate-draft", status_code=status.HTTP_201_CREATED)
def generate_unified_letter_draft(
    payload: UnifiedLetterDraftRequest,
    request: Request,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    """Create a DRAFT for any of the 13 official letter types onto the uploaded Word letterhead."""
    dtype = payload.document_type.strip().upper()
    if dtype not in BUILTIN_TEMPLATES:
        raise HTTPException(status_code=400, detail=f"Unsupported letter type: {dtype}")

    # Resolve template: explicit template_id -> type-specific active -> universal COMPANY_LETTERHEAD active
    tpl = None
    if payload.template_id:
        tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == payload.template_id).first()
    if not tpl:
        tpl = (
            db.query(DocumentTemplate)
            .filter(DocumentTemplate.document_type == dtype, DocumentTemplate.is_active.is_(True))
            .order_by(DocumentTemplate.version.desc())
            .first()
        )
    if not tpl:
        tpl = (
            db.query(DocumentTemplate)
            .filter(DocumentTemplate.document_type == "COMPANY_LETTERHEAD", DocumentTemplate.is_active.is_(True))
            .order_by(DocumentTemplate.version.desc())
            .first()
        )
    if not tpl:
        raise HTTPException(
            status_code=400,
            detail="No active Word letterhead template found. Please upload your company letterhead (.docx) in the Templates tab first.",
        )

    recipient_name = ""
    recipient_email = ""
    emp_id = payload.employee_id
    cand_id = payload.candidate_id

    if emp_id:
        emp = db.query(Employee).filter(Employee.employee_id == emp_id).first()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found.")
        recipient_name = emp.name
        recipient_email = emp.work_email or ""
    elif cand_id:
        cand = db.query(Candidate).filter(Candidate.id == cand_id).first()
        if not cand:
            raise HTTPException(status_code=404, detail="Candidate not found.")
        recipient_name = cand.full_name
        recipient_email = cand.email or ""
    else:
        raise HTTPException(status_code=400, detail="Please select an employee or candidate.")

    doc_num = f"EXP-{dtype[:4]}-{date.today().year}-{uuid.uuid4().hex[:6].upper()}"
    merged_fields = {k: str(v) for k, v in (payload.fields or {}).items() if v is not None}
    merged_fields["reference_number"] = doc_num
    merged_fields["document_number"] = doc_num
    merged_fields["certificate_number"] = doc_num
    merged_fields.setdefault("issue_date", date.today().isoformat())
    merged_fields.setdefault("company_legal_name", settings.COMPANY_NAME)
    merged_fields.setdefault("company_name", settings.COMPANY_NAME)

    if payload.signature_id:
        sig_meta = get_signature_by_id(payload.signature_id)
        if not sig_meta:
            raise HTTPException(status_code=404, detail="Selected authority signature not found.")
        merged_fields["_signature_id"] = payload.signature_id
        if not merged_fields.get("authorized_signatory_name"):
            merged_fields["authorized_signatory_name"] = sig_meta["signatory_name"]
        if not merged_fields.get("authorized_signatory_designation"):
            merged_fields["authorized_signatory_designation"] = sig_meta["signatory_designation"]
        if not merged_fields.get("signatory_name"):
            merged_fields["signatory_name"] = sig_meta["signatory_name"]
        if not merged_fields.get("signatory_designation"):
            merged_fields["signatory_designation"] = sig_meta["signatory_designation"]

    signatory = (
        merged_fields.get("authorized_signatory_name")
        or merged_fields.get("recommender_name")
        or "Authorized Signatory"
    )

    doc = GeneratedDocument(
        document_number=doc_num,
        document_type=dtype,
        template_id=tpl.id,
        employee_id=emp_id,
        candidate_id=cand_id,
        recipient_name=recipient_name,
        recipient_email=recipient_email,
        status="DRAFT",
        authorized_signatory=signatory,
        placeholder_values=json.dumps(merged_fields),
        remarks=payload.remarks,
        created_by_user_id=hr_user.id,
    )
    db.add(doc)
    db.flush()
    db.add(
        AuditLog(
            actor=hr_user.username,
            actor_role=hr_user.role,
            action="LETTER_DRAFT_CREATED",
            entity_type="GENERATED_DOCUMENT",
            entity_id=str(doc.id),
            reason=f"Created {dtype} draft ({doc_num}) for {recipient_name}",
            ip_address=get_client_ip(request),
        )
    )
    db.commit()
    db.refresh(doc)
    return _serialize_letter(doc)
