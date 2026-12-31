"""HRMS Document Management & PDF Automation APIs (/api/documents/*)."""
import base64
import json
import os
import re
import tempfile
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models import (
    DocumentAuditLog,
    DocumentCategory,
    DocumentCompanySettings,
    DocumentTemplate,
    DocumentTemplateField,
    Employee,
    GeneratedDocument,
    User,
)
from app.rbac import get_user_permissions, require_permission
from app.services.doc_automation_service import (
    COMPANY_SETTING_FIELDS,
    EMPLOYEE_DB_FIELDS,
    VALID_DATA_SOURCES,
    VALID_FIELD_TYPES,
    build_default_field_configs,
    convert_docx_to_pdf,
    enqueue_pdf_generation_job,
    ensure_default_categories_and_settings,
    extract_and_validate_docx_template,
    generated_docs_root,
    render_docx_with_docxtpl,
    resolve_employee_and_company_values,
)
from app.services.object_storage import read_storage_ref, storage_ref_exists

router = APIRouter(tags=["Document Management & PDF Automation"])


# --- Schemas ---
class CategoryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str
    code: Optional[str] = None
    description: Optional[str] = None


class CategoryUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None


class CompanySettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    company_name: str
    company_address: str = ""
    company_email: str = ""
    company_phone: str = ""
    company_website: str = ""
    default_signatory_name: str = "HR Director"
    default_signatory_designation: str = "Authorized Signatory"
    document_number_prefix: str = "EXP"


class TemplateUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: Optional[str] = None
    description: Optional[str] = None
    category_id: Optional[int] = None
    is_active: Optional[bool] = None


class FieldMappingItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    placeholder_name: str
    field_label: str
    field_type: str = "TEXT"
    data_source: str = "MANUAL"
    database_field_mapping: Optional[str] = None
    required: bool = True
    editable: bool = True
    default_value: Optional[str] = ""
    dropdown_options: Optional[List[str]] = None
    display_order: int = 0


class TemplateFieldsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    fields: List[FieldMappingItem]


class TemplateTestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    sample_values: Dict[str, Any] = {}


class DocumentGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    employee_id: str
    template_id: int
    field_values: Dict[str, Any] = {}
    remarks: Optional[str] = None
    idempotency_key: Optional[str] = None
    sync: bool = False


# --- Serializers ---
def _serialize_category(c: DocumentCategory) -> dict:
    return {
        "id": c.id,
        "code": c.code,
        "name": c.name,
        "description": c.description,
        "is_active": c.is_active,
        "is_system": c.is_system,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _serialize_field(f: DocumentTemplateField) -> dict:
    opts = []
    if f.dropdown_options:
        try:
            opts = json.loads(f.dropdown_options)
        except Exception:
            opts = []
    return {
        "id": f.id,
        "template_id": f.template_id,
        "template_version": f.template_version,
        "placeholder_name": f.placeholder_name,
        "field_label": f.field_label,
        "field_type": f.field_type,
        "data_source": f.data_source,
        "database_field_mapping": f.database_field_mapping,
        "required": f.required,
        "editable": f.editable,
        "default_value": f.default_value or "",
        "dropdown_options": opts,
        "display_order": f.display_order,
    }


def _serialize_template(t: DocumentTemplate, cat_map: Dict[int, DocumentCategory], user_map: Dict[int, str], field_counts: Dict[int, int]) -> dict:
    cat = cat_map.get(t.category_id) if t.category_id else None
    placeholders = []
    if t.detected_placeholders:
        try:
            placeholders = json.loads(t.detected_placeholders)
        except Exception:
            placeholders = []
    return {
        "id": t.id,
        "name": t.name,
        "document_type": t.document_type,
        "category_id": t.category_id,
        "category_name": cat.name if cat else t.document_type.replace("_", " ").title(),
        "category_code": cat.code if cat else t.document_type,
        "description": t.description or "",
        "template_group_key": t.template_group_key,
        "version": t.version,
        "original_filename": t.original_filename,
        "sha256_checksum": t.sha256_checksum,
        "detected_placeholders": placeholders,
        "field_count": field_counts.get(t.id, len(placeholders)),
        "is_active": t.is_active,
        "status": "ACTIVE" if t.is_active else "INACTIVE",
        "created_by": user_map.get(t.uploaded_by_user_id, "System") if t.uploaded_by_user_id else "System",
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }


def _serialize_generated_doc(
    d: GeneratedDocument,
    tpl_map: Dict[int, DocumentTemplate],
    user_map: Dict[int, str],
) -> dict:
    tpl = tpl_map.get(d.template_id) if d.template_id else None
    snapshot = {}
    if d.placeholder_values:
        try:
            snapshot = json.loads(d.placeholder_values)
        except Exception:
            snapshot = {}
    pdf_ready = bool(d.pdf_storage_path and storage_ref_exists(d.pdf_storage_path))
    docx_ready = bool(
        (d.docx_storage_path and storage_ref_exists(d.docx_storage_path))
        or (d.storage_path and d.storage_path.endswith(".docx") and storage_ref_exists(d.storage_path))
    )
    return {
        "id": d.id,
        "document_number": d.document_number,
        "document_type": d.document_type,
        "template_id": d.template_id,
        "template_name": tpl.name if tpl else d.document_type.replace("_", " ").title(),
        "template_version": d.template_version,
        "employee_id": d.employee_id,
        "employee_name": d.recipient_name,
        "recipient_email": d.recipient_email,
        "status": d.status,
        "job_status": d.job_status or "COMPLETED",
        "job_error": d.job_error,
        "pdf_ready": pdf_ready,
        "docx_ready": docx_ready,
        "generated_by": user_map.get(d.created_by_user_id, "HR") if d.created_by_user_id else "HR",
        "generated_at": (d.issued_at or d.created_at).isoformat() if (d.issued_at or d.created_at) else None,
        "field_values_snapshot": snapshot,
        "remarks": d.remarks,
    }


def _validate_field_mappings_ready_for_activation(fields: List[DocumentTemplateField]) -> None:
    """Block activating a template if any required mapping points to an invalid DB/company key."""
    for f in fields:
        if f.data_source == "EMPLOYEE_DB":
            if not f.database_field_mapping or f.database_field_mapping not in EMPLOYEE_DB_FIELDS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot activate template: placeholder '{{{{{f.placeholder_name}}}}}' has an invalid or missing Employee Database mapping.",
                )
        elif f.data_source == "COMPANY_SETTINGS":
            if not f.database_field_mapping or f.database_field_mapping not in COMPANY_SETTING_FIELDS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot activate template: placeholder '{{{{{f.placeholder_name}}}}}' has an invalid or missing Company Settings mapping.",
                )


def _assemble_authoritative_context(
    db: Session,
    template: DocumentTemplate,
    fields: List[DocumentTemplateField],
    employee: Employee,
    document_number: str,
    submitted_values: Dict[str, Any],
    validate_required: bool = True,
) -> Dict[str, str]:
    """Build final placeholder values: authoritative DB values for non-editable fields + validated manual input."""
    db_values = resolve_employee_and_company_values(db, employee, document_number)
    final_ctx: Dict[str, str] = {}
    missing_required: List[str] = []

    for f in fields:
        key = f.placeholder_name
        auto_val = ""
        if f.data_source in ("EMPLOYEE_DB", "COMPANY_SETTINGS") and f.database_field_mapping:
            auto_val = db_values.get(f.database_field_mapping, "")

        # Authoritative rule: if field is DB/Company sourced and NOT editable, NEVER trust client override
        if f.data_source in ("EMPLOYEE_DB", "COMPANY_SETTINGS") and not f.editable:
            val = auto_val if auto_val != "" else (f.default_value or "")
        else:
            raw_submitted = submitted_values.get(key)
            if raw_submitted is not None and str(raw_submitted).strip() != "":
                val = str(raw_submitted).strip()
            elif auto_val != "":
                val = auto_val
            else:
                val = (f.default_value or "").strip()

        # Basic field-type validation
        if val:
            if f.field_type == "DATE":
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", val):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Field '{f.field_label}' must be a valid date in YYYY-MM-DD format.",
                    )
            elif f.field_type == "EMAIL":
                if "@" not in val or "." not in val.split("@")[-1]:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Field '{f.field_label}' must be a valid email address.",
                    )
            elif f.field_type == "NUMBER":
                try:
                    float(val.replace(",", ""))
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Field '{f.field_label}' must be a valid number.",
                    )

        if validate_required and f.required and not val:
            missing_required.append(f.field_label or key)

        final_ctx[key] = val

    if missing_required:
        raise HTTPException(
            status_code=400,
            detail=f"Missing required field(s): {', '.join(missing_required)}",
        )
    return final_ctx


# --- 1. Categories & Company Settings & Field Catalog ---
@router.get("/api/documents/field-catalog")
def get_field_catalog(
    hr_user: User = Depends(require_permission("employee.read.all")),
):
    return {
        "field_types": sorted(VALID_FIELD_TYPES),
        "data_sources": sorted(VALID_DATA_SOURCES),
        "employee_db_fields": [{"key": k, "label": v} for k, v in EMPLOYEE_DB_FIELDS.items()],
        "company_setting_fields": [{"key": k, "label": v} for k, v in COMPANY_SETTING_FIELDS.items()],
    }


@router.get("/api/documents/categories")
def list_document_categories(
    include_inactive: bool = False,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    ensure_default_categories_and_settings(db)
    q = db.query(DocumentCategory)
    if not include_inactive:
        q = q.filter(DocumentCategory.is_active.is_(True))
    return [_serialize_category(c) for c in q.order_by(DocumentCategory.is_system.desc(), DocumentCategory.name.asc()).all()]


@router.post("/api/documents/categories", status_code=status.HTTP_201_CREATED)
def create_document_category(
    payload: CategoryCreateRequest,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Category name is required.")
    raw_code = (payload.code or name).strip().upper()
    code = re.sub(r"[^A-Z0-9]+", "_", raw_code).strip("_")[:60]
    if not code:
        raise HTTPException(status_code=400, detail="Valid category code could not be derived.")
    if db.query(DocumentCategory).filter(DocumentCategory.code == code).first():
        raise HTTPException(status_code=409, detail=f"Document category '{code}' already exists.")

    cat = DocumentCategory(
        code=code,
        name=name,
        description=(payload.description or "").strip() or None,
        is_active=True,
        is_system=False,
        created_by_user_id=hr_user.id,
    )
    db.add(cat)
    db.commit()
    db.refresh(cat)
    return _serialize_category(cat)


@router.put("/api/documents/categories/{cat_id}")
def update_document_category(
    cat_id: int,
    payload: CategoryUpdateRequest,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    cat = db.query(DocumentCategory).filter(DocumentCategory.id == cat_id).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Document category not found.")
    if payload.name is not None and payload.name.strip():
        cat.name = payload.name.strip()
    if payload.description is not None:
        cat.description = payload.description.strip()
    if payload.is_active is not None:
        cat.is_active = payload.is_active
    db.commit()
    db.refresh(cat)
    return _serialize_category(cat)


@router.get("/api/documents/settings")
def get_document_settings(
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    comp = ensure_default_categories_and_settings(db)
    return {
        "company_name": comp.company_name,
        "company_address": comp.company_address,
        "company_email": comp.company_email,
        "company_phone": comp.company_phone,
        "company_website": comp.company_website,
        "default_signatory_name": comp.default_signatory_name,
        "default_signatory_designation": comp.default_signatory_designation,
        "document_number_prefix": comp.document_number_prefix,
        "updated_at": comp.updated_at.isoformat() if comp.updated_at else None,
    }


@router.put("/api/documents/settings")
def update_document_settings(
    payload: CompanySettingsUpdateRequest,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    comp = ensure_default_categories_and_settings(db)
    comp.company_name = payload.company_name.strip() or comp.company_name
    comp.company_address = payload.company_address.strip()
    comp.company_email = payload.company_email.strip()
    comp.company_phone = payload.company_phone.strip()
    comp.company_website = payload.company_website.strip()
    comp.default_signatory_name = payload.default_signatory_name.strip() or "HR Director"
    comp.default_signatory_designation = payload.default_signatory_designation.strip() or "Authorized Signatory"
    comp.document_number_prefix = re.sub(r"[^A-Z0-9]", "", payload.document_number_prefix.upper())[:12] or "EXP"
    comp.updated_by_user_id = hr_user.id
    db.commit()
    db.refresh(comp)
    return {"message": "Document company settings updated.", "company_name": comp.company_name}


# --- 2. Template Manager & Versioning ---
@router.post("/api/documents/templates", status_code=status.HTTP_201_CREATED)
def upload_word_template(
    name: str = Form(...),
    category_id: int = Form(...),
    description: str = Form(""),
    parent_template_id: Optional[int] = Form(None),
    file: UploadFile = File(...),
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    ensure_default_categories_and_settings(db)
    cat = db.query(DocumentCategory).filter(DocumentCategory.id == category_id).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Selected document category not found.")

    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Template name is required.")

    orig_name, stored_name, storage_path, checksum, detected = extract_and_validate_docx_template(file)

    # Determine version & template group key
    group_key = None
    next_version = 1
    if parent_template_id:
        parent = db.query(DocumentTemplate).filter(DocumentTemplate.id == parent_template_id).first()
        if not parent:
            raise HTTPException(status_code=404, detail="Parent template not found for versioning.")
        group_key = parent.template_group_key or f"grp_{parent.id}"
        if not parent.template_group_key:
            parent.template_group_key = group_key
        max_ver = (
            db.query(func.max(DocumentTemplate.version))
            .filter(DocumentTemplate.template_group_key == group_key)
            .scalar()
            or parent.version
        )
        next_version = int(max_ver) + 1
    else:
        group_key = f"grp_{uuid.uuid4().hex[:10]}"

    tpl = DocumentTemplate(
        name=clean_name,
        document_type=cat.code,
        category_id=cat.id,
        description=description.strip() or None,
        template_group_key=group_key,
        target_audience="BOTH",
        version=next_version,
        original_filename=orig_name,
        stored_filename=stored_name,
        storage_path=storage_path,
        sha256_checksum=checksum,
        detected_placeholders=json.dumps(detected),
        is_active=False,  # Must be configured/tested before explicit activation
        uploaded_by_user_id=hr_user.id,
    )
    db.add(tpl)
    db.flush()

    field_rows = build_default_field_configs(tpl.id, tpl.version, detected)
    db.add_all(field_rows)
    db.add(
        DocumentAuditLog(
            template_id=tpl.id,
            action="TEMPLATE_UPLOADED",
            performed_by_user_id=hr_user.id,
            performed_by_username=hr_user.username,
            additional_details=json.dumps({
                "name": tpl.name,
                "version": tpl.version,
                "category": cat.code,
                "placeholders": detected,
            }),
        )
    )
    db.commit()
    db.refresh(tpl)

    fields = (
        db.query(DocumentTemplateField)
        .filter(DocumentTemplateField.template_id == tpl.id)
        .order_by(DocumentTemplateField.display_order.asc())
        .all()
    )
    return {
        "template": _serialize_template(tpl, {cat.id: cat}, {hr_user.id: hr_user.username}, {tpl.id: len(fields)}),
        "fields": [_serialize_field(f) for f in fields],
        "warning": (
            "No {{placeholder}} tags were detected in this Word file. You can still activate it as a static letter."
            if not detected
            else None
        ),
    }


@router.get("/api/documents/templates")
def list_word_templates(
    category_id: Optional[int] = None,
    active_only: bool = False,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    ensure_default_categories_and_settings(db)
    q = db.query(DocumentTemplate).filter(
        or_(
            DocumentTemplate.description.is_(None),
            ~DocumentTemplate.description.startswith("[ARCHIVED]"),
        )
    )
    if category_id:
        q = q.filter(DocumentTemplate.category_id == category_id)
    if active_only:
        q = q.filter(DocumentTemplate.is_active.is_(True))
    templates = q.order_by(DocumentTemplate.created_at.desc(), DocumentTemplate.version.desc()).all()

    cat_map = {c.id: c for c in db.query(DocumentCategory).all()}
    user_map = {u.id: u.username for u in db.query(User.id, User.username).all()}
    field_counts: Dict[int, int] = dict(
        db.query(DocumentTemplateField.template_id, func.count(DocumentTemplateField.id))
        .group_by(DocumentTemplateField.template_id)
        .all()
    )
    return [_serialize_template(t, cat_map, user_map, field_counts) for t in templates]


@router.get("/api/documents/templates/{template_id}")
def get_word_template_detail(
    template_id: int,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")
    cat_map = {c.id: c for c in db.query(DocumentCategory).all()}
    user_map = {u.id: u.username for u in db.query(User.id, User.username).all()}
    fields = (
        db.query(DocumentTemplateField)
        .filter(DocumentTemplateField.template_id == tpl.id)
        .order_by(DocumentTemplateField.display_order.asc())
        .all()
    )
    versions = []
    if tpl.template_group_key:
        siblings = (
            db.query(DocumentTemplate)
            .filter(DocumentTemplate.template_group_key == tpl.template_group_key)
            .order_by(DocumentTemplate.version.desc())
            .all()
        )
        versions = [
            {
                "id": s.id,
                "version": s.version,
                "original_filename": s.original_filename,
                "is_active": s.is_active,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in siblings
        ]
    return {
        "template": _serialize_template(tpl, cat_map, user_map, {tpl.id: len(fields)}),
        "fields": [_serialize_field(f) for f in fields],
        "versions": versions,
    }


@router.put("/api/documents/templates/{template_id}")
def update_word_template(
    template_id: int,
    payload: TemplateUpdateRequest,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")

    if payload.name is not None and payload.name.strip():
        tpl.name = payload.name.strip()
    if payload.description is not None:
        tpl.description = payload.description.strip()
    if payload.category_id is not None:
        cat = db.query(DocumentCategory).filter(DocumentCategory.id == payload.category_id).first()
        if not cat:
            raise HTTPException(status_code=404, detail="Category not found.")
        tpl.category_id = cat.id
        tpl.document_type = cat.code

    if payload.is_active is True:
        if not storage_ref_exists(tpl.storage_path):
            raise HTTPException(
                status_code=404,
                detail="Template file is missing from persistent storage. Re-upload the original DOCX before activating.",
            )
        fields = db.query(DocumentTemplateField).filter(DocumentTemplateField.template_id == tpl.id).all()
        _validate_field_mappings_ready_for_activation(fields)
        # Deactivate other versions in the same template group while retaining them
        if tpl.template_group_key:
            db.query(DocumentTemplate).filter(
                DocumentTemplate.template_group_key == tpl.template_group_key,
                DocumentTemplate.id != tpl.id,
            ).update({DocumentTemplate.is_active: False}, synchronize_session=False)
        tpl.is_active = True
        tpl.approved_by_user_id = hr_user.id
        action = "TEMPLATE_ACTIVATED"
    elif payload.is_active is False:
        tpl.is_active = False
        action = "TEMPLATE_DEACTIVATED"
    else:
        action = "TEMPLATE_UPDATED"

    db.add(
        DocumentAuditLog(
            template_id=tpl.id,
            action=action,
            performed_by_user_id=hr_user.id,
            performed_by_username=hr_user.username,
            additional_details=json.dumps({"version": tpl.version, "is_active": tpl.is_active}),
        )
    )
    db.commit()
    db.refresh(tpl)
    cat_map = {c.id: c for c in db.query(DocumentCategory).all()}
    user_map = {u.id: u.username for u in db.query(User.id, User.username).all()}
    return _serialize_template(tpl, cat_map, user_map, {})


@router.delete("/api/documents/templates/{template_id}")
def archive_word_template(
    template_id: int,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    """Safely deactivate/archive a template without deleting referenced historical documents."""
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")
    tpl.is_active = False
    db.add(
        DocumentAuditLog(
            template_id=tpl.id,
            action="TEMPLATE_ARCHIVED",
            performed_by_user_id=hr_user.id,
            performed_by_username=hr_user.username,
            additional_details=json.dumps({"name": tpl.name, "version": tpl.version}),
        )
    )
    db.commit()
    return {"message": "Template deactivated safely; historical generated documents preserved.", "id": tpl.id}


@router.get("/api/documents/templates/{template_id}/fields")
def get_template_fields(
    template_id: int,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")
    fields = (
        db.query(DocumentTemplateField)
        .filter(DocumentTemplateField.template_id == tpl.id)
        .order_by(DocumentTemplateField.display_order.asc())
        .all()
    )
    # Backfill field rows if template was uploaded via legacy route
    if not fields and tpl.detected_placeholders:
        try:
            detected = json.loads(tpl.detected_placeholders)
        except Exception:
            detected = []
        if detected:
            fields = build_default_field_configs(tpl.id, tpl.version, detected)
            db.add_all(fields)
            db.commit()
    return [_serialize_field(f) for f in fields]


@router.put("/api/documents/templates/{template_id}/fields")
def update_template_fields(
    template_id: int,
    payload: TemplateFieldsUpdateRequest,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")

    existing = {
        f.placeholder_name: f
        for f in db.query(DocumentTemplateField).filter(DocumentTemplateField.template_id == tpl.id).all()
    }

    for idx, item in enumerate(payload.fields):
        ftype = item.field_type.strip().upper()
        source = item.data_source.strip().upper()
        if ftype not in VALID_FIELD_TYPES:
            raise HTTPException(status_code=400, detail=f"Invalid field_type '{ftype}' for '{item.placeholder_name}'.")
        if source not in VALID_DATA_SOURCES:
            raise HTTPException(status_code=400, detail=f"Invalid data_source '{source}' for '{item.placeholder_name}'.")
        mapping = (item.database_field_mapping or "").strip() or None
        if source == "EMPLOYEE_DB" and mapping not in EMPLOYEE_DB_FIELDS:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid Employee Database mapping '{mapping}' for '{item.placeholder_name}'.",
            )
        if source == "COMPANY_SETTINGS" and mapping not in COMPANY_SETTING_FIELDS:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid Company Settings mapping '{mapping}' for '{item.placeholder_name}'.",
            )
        if source == "MANUAL":
            mapping = None

        row = existing.get(item.placeholder_name)
        if not row:
            row = DocumentTemplateField(
                template_id=tpl.id,
                template_version=tpl.version,
                placeholder_name=item.placeholder_name,
            )
            db.add(row)
        row.field_label = item.field_label.strip() or item.placeholder_name
        row.field_type = ftype
        row.data_source = source
        row.database_field_mapping = mapping
        row.required = bool(item.required)
        row.editable = bool(item.editable)
        row.default_value = item.default_value or ""
        row.dropdown_options = json.dumps(item.dropdown_options) if item.dropdown_options else None
        row.display_order = idx

    db.add(
        DocumentAuditLog(
            template_id=tpl.id,
            action="TEMPLATE_FIELDS_CONFIGURED",
            performed_by_user_id=hr_user.id,
            performed_by_username=hr_user.username,
            additional_details=json.dumps({"field_count": len(payload.fields)}),
        )
    )
    db.commit()
    updated = (
        db.query(DocumentTemplateField)
        .filter(DocumentTemplateField.template_id == tpl.id)
        .order_by(DocumentTemplateField.display_order.asc())
        .all()
    )
    return [_serialize_field(f) for f in updated]


@router.post("/api/documents/templates/{template_id}/test")
def test_word_template_generation(
    template_id: int,
    payload: TemplateTestRequest,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    """Generate a test DOCX + PDF with sample values to verify layout and mappings before activation."""
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")
    fields = (
        db.query(DocumentTemplateField)
        .filter(DocumentTemplateField.template_id == tpl.id)
        .order_by(DocumentTemplateField.display_order.asc())
        .all()
    )
    _validate_field_mappings_ready_for_activation(fields)

    comp = ensure_default_categories_and_settings(db)
    sample_ctx: Dict[str, str] = {}
    for f in fields:
        supplied = payload.sample_values.get(f.placeholder_name)
        if supplied is not None and str(supplied).strip():
            sample_ctx[f.placeholder_name] = str(supplied).strip()
        elif f.default_value:
            sample_ctx[f.placeholder_name] = f.default_value
        elif f.database_field_mapping == "company.company_name":
            sample_ctx[f.placeholder_name] = comp.company_name
        elif f.database_field_mapping == "system.issue_date" or f.field_type == "DATE":
            sample_ctx[f.placeholder_name] = date.today().isoformat()
        elif f.database_field_mapping == "system.document_number":
            sample_ctx[f.placeholder_name] = f"{comp.document_number_prefix}-TEST-001"
        else:
            sample_ctx[f.placeholder_name] = f"Sample {f.field_label}"

    with tempfile.TemporaryDirectory() as tmpdir:
        test_docx = os.path.join(tmpdir, "test_render.docx")
        test_pdf = os.path.join(tmpdir, "test_render.pdf")
        _, preview_lines = render_docx_with_docxtpl(tpl.storage_path, sample_ctx, test_docx)
        pdf_sha, pages, converter = convert_docx_to_pdf(test_docx, test_pdf)
        with open(test_pdf, "rb") as pf:
            pdf_b64 = base64.b64encode(pf.read()).decode("ascii")
        with open(test_docx, "rb") as df:
            docx_b64 = base64.b64encode(df.read()).decode("ascii")

    return {
        "valid": True,
        "converter": converter,
        "pages": pages,
        "pdf_sha256": pdf_sha,
        "preview_lines": preview_lines,
        "sample_values_used": sample_ctx,
        "pdf_base64": pdf_b64,
        "docx_base64": docx_b64,
    }


# --- 3. Generate Documents, Preview, Job Status, Retry, Reissue & Secure Download ---
@router.get("/api/documents/prefill")
def prefill_document_generation(
    template_id: int = Query(...),
    employee_id: str = Query(...),
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")
    emp = db.query(Employee).filter(Employee.employee_id == employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")

    comp = ensure_default_categories_and_settings(db)
    preview_doc_num = f"{comp.document_number_prefix}-{tpl.document_type[:4]}-{date.today().year}-AUTO"
    db_values = resolve_employee_and_company_values(db, emp, preview_doc_num)
    fields = (
        db.query(DocumentTemplateField)
        .filter(DocumentTemplateField.template_id == tpl.id)
        .order_by(DocumentTemplateField.display_order.asc())
        .all()
    )

    resolved_fields = []
    for f in fields:
        val = ""
        if f.data_source in ("EMPLOYEE_DB", "COMPANY_SETTINGS") and f.database_field_mapping:
            val = db_values.get(f.database_field_mapping, "")
        if not val and f.default_value:
            val = f.default_value
        resolved_fields.append({
            **_serialize_field(f),
            "resolved_value": val,
        })

    return {
        "template_id": tpl.id,
        "template_name": tpl.name,
        "template_version": tpl.version,
        "employee_id": emp.employee_id,
        "employee_name": emp.name,
        "fields": resolved_fields,
    }


@router.post("/api/documents/preview")
def preview_document_before_generate(
    payload: DocumentGenerateRequest,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == payload.template_id).first()
    if not tpl or not tpl.is_active:
        raise HTTPException(status_code=400, detail="Selected template is not found or not active.")
    emp = db.query(Employee).filter(Employee.employee_id == payload.employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")
    if emp.user_id and emp.user_id == hr_user.id:
        raise HTTPException(status_code=403, detail="You cannot generate or issue an official document to yourself.")

    comp = ensure_default_categories_and_settings(db)
    preview_doc_num = f"{comp.document_number_prefix}-{tpl.document_type[:4]}-{date.today().year}-PREVIEW"
    fields = (
        db.query(DocumentTemplateField)
        .filter(DocumentTemplateField.template_id == tpl.id)
        .order_by(DocumentTemplateField.display_order.asc())
        .all()
    )
    ctx = _assemble_authoritative_context(
        db=db,
        template=tpl,
        fields=fields,
        employee=emp,
        document_number=preview_doc_num,
        submitted_values=payload.field_values,
        validate_required=True,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        out_docx = os.path.join(tmpdir, "preview.docx")
        _, preview_lines = render_docx_with_docxtpl(tpl.storage_path, ctx, out_docx)
    return {
        "template_name": tpl.name,
        "template_version": tpl.version,
        "employee_name": emp.name,
        "resolved_values": ctx,
        "preview_lines": preview_lines,
    }


@router.post("/api/documents/generate", status_code=status.HTTP_202_ACCEPTED)
def generate_document_pdf(
    payload: DocumentGenerateRequest,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    # Idempotency check to avoid duplicate generation on retries
    if payload.idempotency_key:
        existing = (
            db.query(GeneratedDocument)
            .filter(GeneratedDocument.idempotency_key == payload.idempotency_key.strip())
            .first()
        )
        if existing:
            return {
                "id": existing.id,
                "document_number": existing.document_number,
                "status": existing.status,
                "job_status": existing.job_status,
                "job_error": existing.job_error,
                "deduplicated": True,
            }

    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == payload.template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found.")
    if not tpl.is_active:
        raise HTTPException(status_code=400, detail="Only active templates can be used to generate official documents.")

    emp = db.query(Employee).filter(Employee.employee_id == payload.employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")
    if emp.user_id and emp.user_id == hr_user.id:
        raise HTTPException(status_code=403, detail="You cannot generate or issue an official document to yourself.")

    comp = ensure_default_categories_and_settings(db)
    doc_num = f"{comp.document_number_prefix}-{tpl.document_type[:4]}-{date.today().year}-{uuid.uuid4().hex[:6].upper()}"
    fields = (
        db.query(DocumentTemplateField)
        .filter(DocumentTemplateField.template_id == tpl.id)
        .order_by(DocumentTemplateField.display_order.asc())
        .all()
    )
    final_ctx = _assemble_authoritative_context(
        db=db,
        template=tpl,
        fields=fields,
        employee=emp,
        document_number=doc_num,
        submitted_values=payload.field_values,
        validate_required=True,
    )

    doc = GeneratedDocument(
        document_number=doc_num,
        document_type=tpl.document_type,
        template_id=tpl.id,
        template_version=tpl.version,
        employee_id=emp.employee_id,
        recipient_name=emp.name,
        recipient_email=emp.work_email,
        status="DRAFT",
        job_status="QUEUED",
        placeholder_values=json.dumps(final_ctx),
        authorized_signatory=final_ctx.get("signatory_name") or final_ctx.get("authorized_signatory_name") or comp.default_signatory_name,
        remarks=(payload.remarks or "").strip() or None,
        idempotency_key=payload.idempotency_key.strip() if payload.idempotency_key else None,
        created_by_user_id=hr_user.id,
        approved_by_user_id=hr_user.id,
    )
    db.add(doc)
    db.flush()
    db.add(
        DocumentAuditLog(
            document_id=doc.id,
            template_id=tpl.id,
            action="DOCUMENT_GENERATION_QUEUED",
            performed_by_user_id=hr_user.id,
            performed_by_username=hr_user.username,
            additional_details=json.dumps({
                "document_number": doc_num,
                "employee_id": emp.employee_id,
                "template_version": tpl.version,
            }),
        )
    )
    db.commit()
    db.refresh(doc)

    enqueue_pdf_generation_job(doc.id, hr_user.id, hr_user.username, sync=payload.sync)
    db.refresh(doc)
    return {
        "id": doc.id,
        "document_number": doc.document_number,
        "status": doc.status,
        "job_status": doc.job_status,
        "job_error": doc.job_error,
        "deduplicated": False,
    }


@router.post("/api/documents/{doc_id}/retry")
def retry_failed_document_job(
    doc_id: int,
    sync: bool = False,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Generated document not found.")
    if doc.job_status == "COMPLETED" and doc.pdf_storage_path and storage_ref_exists(doc.pdf_storage_path):
        return {"id": doc.id, "job_status": "COMPLETED", "message": "Document PDF is already generated."}
    doc.job_status = "QUEUED"
    doc.job_error = None
    db.commit()
    enqueue_pdf_generation_job(doc.id, hr_user.id, hr_user.username, sync=sync)
    db.refresh(doc)
    return {"id": doc.id, "document_number": doc.document_number, "job_status": doc.job_status, "job_error": doc.job_error}


@router.post("/api/documents/{doc_id}/reissue", status_code=status.HTTP_202_ACCEPTED)
def reissue_generated_document(
    doc_id: int,
    sync: bool = False,
    hr_user: User = Depends(require_permission("document.issue")),
    db: Session = Depends(get_db),
):
    """Reissue an existing document as a new immutable document record, leaving the old PDF untouched."""
    orig = db.query(GeneratedDocument).filter(GeneratedDocument.id == doc_id).first()
    if not orig:
        raise HTTPException(status_code=404, detail="Original document not found.")
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == orig.template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template for reissue not found.")

    comp = ensure_default_categories_and_settings(db)
    new_num = f"{comp.document_number_prefix}-{orig.document_type[:4]}-{date.today().year}-{uuid.uuid4().hex[:6].upper()}"
    snap = json.loads(orig.placeholder_values) if orig.placeholder_values else {}
    snap["document_number"] = new_num
    snap["reference_number"] = new_num
    snap["issue_date"] = date.today().isoformat()

    new_doc = GeneratedDocument(
        document_number=new_num,
        document_type=orig.document_type,
        template_id=tpl.id,
        template_version=tpl.version,
        employee_id=orig.employee_id,
        recipient_name=orig.recipient_name,
        recipient_email=orig.recipient_email,
        status="DRAFT",
        job_status="QUEUED",
        placeholder_values=json.dumps(snap),
        authorized_signatory=orig.authorized_signatory,
        remarks=f"Reissued from {orig.document_number}",
        created_by_user_id=hr_user.id,
        approved_by_user_id=hr_user.id,
    )
    db.add(new_doc)
    db.flush()
    db.add(
        DocumentAuditLog(
            document_id=new_doc.id,
            template_id=tpl.id,
            action="DOCUMENT_REISSUED",
            performed_by_user_id=hr_user.id,
            performed_by_username=hr_user.username,
            additional_details=json.dumps({"source_document_number": orig.document_number}),
        )
    )
    db.commit()
    enqueue_pdf_generation_job(new_doc.id, hr_user.id, hr_user.username, sync=sync)
    db.refresh(new_doc)
    return {"id": new_doc.id, "document_number": new_doc.document_number, "job_status": new_doc.job_status}


@router.get("/api/documents")
def list_generated_documents(
    search: Optional[str] = None,
    document_type: Optional[str] = None,
    status_filter: Optional[str] = None,
    job_status: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    hr_user: User = Depends(require_permission("employee.read.all")),
    db: Session = Depends(get_db),
):
    q = db.query(GeneratedDocument)
    if search and search.strip():
        s = f"%{search.strip()}%"
        q = q.filter(
            or_(
                GeneratedDocument.recipient_name.ilike(s),
                GeneratedDocument.employee_id.ilike(s),
                GeneratedDocument.document_number.ilike(s),
            )
        )
    if document_type and document_type != "ALL":
        q = q.filter(GeneratedDocument.document_type == document_type.upper())
    if status_filter and status_filter != "ALL":
        q = q.filter(GeneratedDocument.status == status_filter.upper())
    if job_status and job_status != "ALL":
        q = q.filter(GeneratedDocument.job_status == job_status.upper())
    if date_from:
        q = q.filter(GeneratedDocument.created_at >= datetime.combine(date_from, datetime.min.time(), tzinfo=timezone.utc))
    if date_to:
        q = q.filter(GeneratedDocument.created_at <= datetime.combine(date_to, datetime.max.time(), tzinfo=timezone.utc))

    rows = q.order_by(GeneratedDocument.created_at.desc()).limit(200).all()
    tpl_map = {t.id: t for t in db.query(DocumentTemplate).all()}
    user_map = {u.id: u.username for u in db.query(User.id, User.username).all()}
    return [_serialize_generated_doc(d, tpl_map, user_map) for d in rows]


def _authorize_document_access(doc: GeneratedDocument, current_user: User, db: Session) -> None:
    """Allow HR/Admin/Auditor with employee.read.all OR the strictly owning employee."""
    perms = set(get_user_permissions(current_user, db))
    if "employee.read.all" in perms:
        return
    emp = db.query(Employee).filter(Employee.user_id == current_user.id).first()
    if emp and doc.status == "ISSUED":
        norm_email = (emp.work_email or "").strip().lower()
        if doc.employee_id == emp.employee_id or (doc.recipient_email and doc.recipient_email.strip().lower() == norm_email):
            return
    raise HTTPException(status_code=404, detail="Document not found.")


@router.get("/api/documents/{doc_id}/status")
def get_document_job_status(
    doc_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    _authorize_document_access(doc, current_user, db)

    tpl_map = {t.id: t for t in db.query(DocumentTemplate).filter(DocumentTemplate.id == doc.template_id).all()} if doc.template_id else {}
    user_map = {u.id: u.username for u in db.query(User.id, User.username).all()}
    audits = (
        db.query(DocumentAuditLog)
        .filter(DocumentAuditLog.document_id == doc.id)
        .order_by(DocumentAuditLog.timestamp.desc())
        .limit(20)
        .all()
    )
    return {
        **_serialize_generated_doc(doc, tpl_map, user_map),
        "audit_logs": [
            {
                "id": a.id,
                "action": a.action,
                "performed_by": a.performed_by_username,
                "timestamp": a.timestamp.isoformat() if a.timestamp else None,
                "additional_details": a.additional_details,
            }
            for a in audits
        ],
    }


@router.get("/api/documents/templates/{template_id}/download")
def download_document_template(
    template_id: int,
    hr_user: User = Depends(require_permission("document.template.manage")),
    db: Session = Depends(get_db),
):
    """Download an uploaded DOCX template from persistent Neon Object Storage."""
    tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == template_id).first()
    if not tpl or not tpl.storage_path:
        raise HTTPException(status_code=404, detail="Template not found.")
    try:
        content = read_storage_ref(tpl.storage_path, allowed_local_root=settings.STORAGE_DIR)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Template file not found in persistent storage.") from exc
    safe_name = re.sub(r'[^A-Za-z0-9._-]', "_", tpl.original_filename or f"template_{tpl.id}.docx")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@router.get("/api/documents/{doc_id}/download")
def download_generated_document(
    doc_id: int,
    format: str = Query("pdf", pattern="^(pdf|docx)$"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    _authorize_document_access(doc, current_user, db)

    if format == "pdf":
        target = doc.pdf_storage_path or (doc.storage_path if (doc.storage_path or "").endswith(".pdf") else None)
        media_type = "application/pdf"
        ext = ".pdf"
    else:
        target = doc.docx_storage_path or (doc.storage_path if (doc.storage_path or "").endswith(".docx") else None)
        media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ext = ".docx"

    if not target:
        raise HTTPException(status_code=404, detail=f"Requested {format.upper()} file is not available for this document.")
    try:
        content = read_storage_ref(target, allowed_local_root=settings.STORAGE_DIR)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Document file not found in persistent storage.") from exc

    db.add(
        DocumentAuditLog(
            document_id=doc.id,
            template_id=doc.template_id,
            action=f"DOCUMENT_DOWNLOADED_{format.upper()}",
            performed_by_user_id=current_user.id,
            performed_by_username=current_user.username,
            additional_details=json.dumps({"document_number": doc.document_number}),
        )
    )
    db.commit()

    safe_name = re.sub(r'[^A-Za-z0-9._-]', "_", f"{doc.document_number}{ext}")
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@router.get("/api/employees/{employee_id}/documents")
def get_employee_document_history(
    employee_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return generated official documents for an employee (HR/Admin/Auditor OR strictly that employee)."""
    perms = set(get_user_permissions(current_user, db))
    if "employee.read.all" not in perms:
        own_emp = db.query(Employee).filter(Employee.user_id == current_user.id).first()
        if not own_emp or own_emp.employee_id != employee_id:
            raise HTTPException(status_code=403, detail="Access denied: you can only view your own documents.")

    emp = db.query(Employee).filter(Employee.employee_id == employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")

    norm_email = (emp.work_email or "").strip().lower()
    q = db.query(GeneratedDocument).filter(
        or_(
            GeneratedDocument.employee_id == emp.employee_id,
            func.lower(GeneratedDocument.recipient_email) == norm_email,
        )
    )
    if "employee.read.all" not in perms:
        q = q.filter(GeneratedDocument.status == "ISSUED")

    rows = q.order_by(GeneratedDocument.created_at.desc()).all()
    tpl_map = {t.id: t for t in db.query(DocumentTemplate).all()}
    user_map = {u.id: u.username for u in db.query(User.id, User.username).all()}
    return [_serialize_generated_doc(d, tpl_map, user_map) for d in rows]
