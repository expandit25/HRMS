"""Production Document Generation & DOCX-to-PDF Automation Service.

Uses docxtpl (Jinja2 SandboxedEnvironment) for lossless Word (.docx) placeholder
rendering and LibreOffice headless (or Microsoft Word COM on Windows) for
pixel-accurate DOCX -> PDF conversion with pypdf integrity verification.
"""
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from docx import Document as PythonDocxDocument
from docxtpl import DocxTemplate
from fastapi import HTTPException, UploadFile
from jinja2.sandbox import SandboxedEnvironment
from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.config import settings
from app.services.object_storage import materialize_storage_ref, write_storage_object
from app.models import (
    DocumentAuditLog,
    DocumentCategory,
    DocumentCompanySettings,
    DocumentTemplate,
    DocumentTemplateField,
    Employee,
    EmployeeProfileDetail,
    ExitCase,
    GeneratedDocument,
    Notification,
)

logger = logging.getLogger("hrms.doc_automation")

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z][a-zA-Z0-9_]{0,63})\s*\}\}")
_DANGEROUS_PATTERNS = (
    "<!entity",
    "<!doctype",
    "{%",
    "${",
    "{{__",
    "__import__",
    "__class__",
    "__mro__",
    "__subclasses__",
    "eval(",
    "exec(",
    "<script",
)

VALID_FIELD_TYPES = {
    "TEXT",
    "NUMBER",
    "DATE",
    "EMAIL",
    "PHONE",
    "TEXTAREA",
    "DROPDOWN",
    "EMPLOYEE_DB",
    "COMPANY_SETTING",
}

VALID_DATA_SOURCES = {"EMPLOYEE_DB", "COMPANY_SETTINGS", "MANUAL"}

EMPLOYEE_DB_FIELDS: Dict[str, str] = {
    "employee.name": "Employee Full Name",
    "employee.employee_id": "Employee ID",
    "employee.employee_number": "Employee Number",
    "employee.work_email": "Official Work Email",
    "employee.department": "Department",
    "employee.designation": "Designation / Role",
    "employee.date_of_joining": "Date of Joining",
    "employee.date_of_exit": "Date of Exit / Last Working Date",
    "employee.employment_status": "Employment Type / Status",
    "employee.manager_name": "Reporting Manager Name",
    "profile.phone_number": "Phone Number",
    "profile.personal_email": "Personal Email",
    "profile.current_address": "Current Address",
    "profile.permanent_address": "Permanent Address",
    "profile.blood_group": "Blood Group",
    "exit.resignation_date": "Resignation Date",
    "exit.last_working_date": "Exit Last Working Date",
}

COMPANY_SETTING_FIELDS: Dict[str, str] = {
    "company.company_name": "Company Legal Name",
    "company.company_address": "Company Address",
    "company.company_email": "Company Official Email",
    "company.company_phone": "Company Contact Phone",
    "company.company_website": "Company Website",
    "company.default_signatory_name": "Default Signatory Name",
    "company.default_signatory_designation": "Default Signatory Designation",
    "system.issue_date": "Current Issue Date (YYYY-MM-DD)",
    "system.document_number": "Generated Document Number",
}

AUTO_MAP_HINTS: Dict[str, Tuple[str, str, Optional[str], str]] = {
    # placeholder -> (data_source, field_type, db_mapping, label)
    "employee_name": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.name", "Employee Name"),
    "intern_name": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.name", "Intern Name"),
    "employee_id": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.employee_id", "Employee ID"),
    "employee_number": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.employee_number", "Employee Number"),
    "work_email": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.work_email", "Official Work Email"),
    "employee_email": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.work_email", "Employee Email"),
    "intern_email": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.work_email", "Intern Email"),
    "designation": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.designation", "Designation"),
    "internship_role": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.designation", "Role / Designation"),
    "department": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.department", "Department / Team"),
    "joining_date": ("EMPLOYEE_DB", "DATE", "employee.date_of_joining", "Date of Joining"),
    "start_date": ("EMPLOYEE_DB", "DATE", "employee.date_of_joining", "Start Date"),
    "last_working_date": ("EMPLOYEE_DB", "DATE", "employee.date_of_exit", "Last Working Date"),
    "employment_type": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.employment_status", "Employment Type"),
    "reporting_manager": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.manager_name", "Reporting Manager"),
    "supervisor_name": ("EMPLOYEE_DB", "EMPLOYEE_DB", "employee.manager_name", "Reporting Supervisor"),
    "employee_address": ("EMPLOYEE_DB", "EMPLOYEE_DB", "profile.current_address", "Employee Address"),
    "phone_number": ("EMPLOYEE_DB", "PHONE", "profile.phone_number", "Phone Number"),
    "company_name": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.company_name", "Company Name"),
    "company_legal_name": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.company_name", "Company Legal Name"),
    "company_address": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.company_address", "Company Address"),
    "company_email": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.company_email", "Company Email"),
    "company_phone": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.company_phone", "Company Phone"),
    "company_website": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.company_website", "Company Website"),
    "signatory_name": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.default_signatory_name", "Authorised Signatory Name"),
    "signatory_designation": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.default_signatory_designation", "Authorised Signatory Designation"),
    "authorized_signatory_name": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.default_signatory_name", "Authorized Signatory Name"),
    "authorized_signatory": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.default_signatory_name", "Authorized Signatory"),
    "authorized_signatory_designation": ("COMPANY_SETTINGS", "COMPANY_SETTING", "company.default_signatory_designation", "Signatory Designation"),
    "issue_date": ("COMPANY_SETTINGS", "DATE", "system.issue_date", "Issue Date"),
    "letter_date": ("COMPANY_SETTINGS", "DATE", "system.issue_date", "Letter Date"),
    "document_number": ("COMPANY_SETTINGS", "COMPANY_SETTING", "system.document_number", "Document Number"),
    "certificate_number": ("COMPANY_SETTINGS", "COMPANY_SETTING", "system.document_number", "Certificate No."),
    "reference_number": ("COMPANY_SETTINGS", "COMPANY_SETTING", "system.document_number", "Reference Number"),
    "end_date": ("MANUAL", "DATE", None, "End Date"),
    "internship_end_date": ("MANUAL", "DATE", None, "Internship End Date"),
    "duration": ("MANUAL", "TEXT", None, "Total Duration"),
    "internship_duration": ("MANUAL", "TEXT", None, "Internship Duration"),
    "project_name": ("MANUAL", "TEXT", None, "Project / Work Area"),
    "key_responsibilities": ("MANUAL", "TEXTAREA", None, "Key Responsibilities / Work Undertaken"),
    "annual_ctc": ("MANUAL", "TEXT", None, "Annual CTC"),
    "work_location": ("MANUAL", "TEXT", None, "Work Location"),
}

DEFAULT_CATEGORIES: List[Tuple[str, str, str]] = [
    ("OFFER_LETTER", "Offer Letter", "Formal employment offer letter for new hires"),
    ("APPOINTMENT_LETTER", "Appointment Letter", "Official appointment letter upon joining"),
    ("INTERNSHIP_OFFER_LETTER", "Internship Offer Letter", "Offer letter for internship positions"),
    ("INTERNSHIP_COMPLETION_CERTIFICATE", "Internship Completion Certificate", "Certificate confirming successful internship completion"),
    ("EXPERIENCE_LETTER", "Experience Letter", "Employment experience certificate for exiting/past employees"),
    ("RELIEVING_LETTER", "Relieving Letter", "Official relieving letter upon separation"),
    ("LOR", "Letter of Recommendation (LOR)", "Referee-approved recommendation letter"),
    ("EMPLOYMENT_VERIFICATION_LETTER", "Employment Verification Letter", "Confirmation of active employment for external verification"),
    ("CUSTOM_HR_LETTER", "Custom HR Letter", "Custom company letter or memo template"),
]

# Bounded background executor for non-blocking DOCX -> PDF conversion
_pdf_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="hrms-pdf-worker")


def doc_templates_root() -> str:
    root = os.path.abspath(os.path.join(settings.STORAGE_DIR, "letter_templates"))
    os.makedirs(root, exist_ok=True)
    return root


def generated_docs_root() -> str:
    root = os.path.abspath(os.path.join(settings.STORAGE_DIR, "generated_letters"))
    os.makedirs(root, exist_ok=True)
    return root


def ensure_default_categories_and_settings(db: Session) -> DocumentCompanySettings:
    """Idempotently seed system document categories and company settings row."""
    existing_codes = {c for (c,) in db.query(DocumentCategory.code).all()}
    created = False
    for code, name, desc in DEFAULT_CATEGORIES:
        if code not in existing_codes:
            db.add(
                DocumentCategory(
                    code=code,
                    name=name,
                    description=desc,
                    is_active=True,
                    is_system=True,
                )
            )
            created = True

    comp = db.query(DocumentCompanySettings).first()
    if not comp:
        comp = DocumentCompanySettings(
            company_name="EXPANDIT (Digital Business Expansion)",
            company_address="",
            company_email="info@expandit.com",
            company_phone="+91 77605 04707",
            company_website="www.expandit.co.in",
            default_signatory_name="HR Director",
            default_signatory_designation="Authorised Signatory",
            document_number_prefix="EXP",
        )
        db.add(comp)
        created = True

    if created:
        db.commit()
        db.refresh(comp)
    return comp


def extract_and_validate_docx_template(file: UploadFile) -> Tuple[str, str, str, str, List[str]]:
    """Validate uploaded .docx template safely and detect all {{placeholder}} variables."""
    orig_name = os.path.basename(file.filename or "template.docx")
    ext = os.path.splitext(orig_name)[1].lower()
    if ext != ".docx":
        raise HTTPException(
            status_code=400,
            detail="Invalid file type. Only Microsoft Word (.docx) templates are permitted (.docm macros are blocked).",
        )

    content = file.file.read()
    size = len(content)
    max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    if size == 0:
        raise HTTPException(status_code=400, detail="Uploaded Word template file is empty.")
    if size > max_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"Template exceeds maximum file size limit of {settings.MAX_FILE_SIZE_MB}MB.",
        )
    if not content.startswith(b"PK\x03\x04"):
        raise HTTPException(status_code=400, detail="Invalid DOCX file signature (not a valid Word archive).")

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            names = set(zf.namelist())
            if "word/document.xml" not in names:
                raise HTTPException(status_code=400, detail="Corrupted DOCX archive: missing word/document.xml.")
            if any("vbaproject" in n.lower() or n.lower().endswith(".bin") for n in names):
                raise HTTPException(status_code=400, detail="Macro-enabled or embedded binary templates are prohibited.")
            for name in names:
                if name.endswith(".xml") or name.endswith(".rels"):
                    raw_xml = zf.read(name).decode("utf-8", errors="ignore").lower()
                    for bad in _DANGEROUS_PATTERNS:
                        if bad in raw_xml:
                            raise HTTPException(
                                status_code=400,
                                detail="Template rejected: disallowed XML directive or unsafe template expression detected.",
                            )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Unable to read DOCX archive safely.")

    # Detect placeholders using both docxtpl (handles split XML runs) and python-docx scan
    detected: List[str] = []
    seen = set()
    try:
        tpl = DocxTemplate(io.BytesIO(content))
        env = SandboxedEnvironment()
        undeclared = tpl.get_undeclared_template_variables(jinja_env=env)
        for var in sorted(undeclared):
            if re.match(r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$", var) and var not in seen:
                seen.add(var)
                detected.append(var)
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid Jinja/placeholder syntax in Word template. Use {{{{placeholder_name}}}} format. ({exc})",
        )

    # Also scan paragraphs, tables, headers, footers via python-docx for completeness
    try:
        doc = PythonDocxDocument(io.BytesIO(content))
        parts: List[str] = [p.text for p in doc.paragraphs]
        for tbl in doc.tables:
            for row in tbl.rows:
                for cell in row.cells:
                    parts.append(cell.text)
        for sec in doc.sections:
            parts.extend(p.text for p in sec.header.paragraphs)
            parts.extend(p.text for p in sec.footer.paragraphs)
        full_text = "\n".join(parts)
        for bad in _DANGEROUS_PATTERNS:
            if bad in full_text.lower():
                raise HTTPException(status_code=400, detail="Template rejected: disallowed executable expression.")
        for match in _PLACEHOLDER_RE.findall(full_text):
            if match not in seen:
                seen.add(match)
                detected.append(match)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Corrupted or unreadable Word document.")

    checksum = hashlib.sha256(content).hexdigest()
    stored_name = f"tpl_{uuid.uuid4().hex}.docx"
    object_key = f"hrms/letter_templates/{stored_name}"
    storage_ref = write_storage_object(
        content,
        object_key,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    return orig_name, stored_name, storage_ref, checksum, detected


def build_default_field_configs(template_id: int, template_version: int, placeholders: List[str]) -> List[DocumentTemplateField]:
    """Build initial DocumentTemplateField rows with smart auto-mapping for detected placeholders."""
    rows: List[DocumentTemplateField] = []
    for idx, ph in enumerate(placeholders):
        hint = AUTO_MAP_HINTS.get(ph.lower())
        if hint:
            source, ftype, mapping, label = hint
            editable = source == "MANUAL" or ph.lower() in {
                "start_date",
                "internship_role",
                "signatory_name",
                "signatory_designation",
                "authorized_signatory_name",
                "authorized_signatory_designation",
            }
        else:
            source, ftype, mapping = "MANUAL", "TEXT", None
            label = ph.replace("_", " ").title()
            editable = True
            if "date" in ph.lower():
                ftype = "DATE"
            elif "email" in ph.lower():
                ftype = "EMAIL"
            elif "phone" in ph.lower() or "contact" in ph.lower():
                ftype = "PHONE"

        rows.append(
            DocumentTemplateField(
                template_id=template_id,
                template_version=template_version,
                placeholder_name=ph,
                field_label=label,
                field_type=ftype,
                data_source=source,
                database_field_mapping=mapping,
                required=True,
                editable=editable,
                default_value="",
                display_order=idx,
            )
        )
    return rows


def resolve_employee_and_company_values(
    db: Session,
    employee: Employee,
    document_number: str,
) -> Dict[str, str]:
    """Fetch authoritative employee, profile, exit, and company settings values from DB."""
    comp = ensure_default_categories_and_settings(db)
    prof = db.query(EmployeeProfileDetail).filter(EmployeeProfileDetail.employee_id == employee.employee_id).first()
    exit_case = (
        db.query(ExitCase)
        .filter(ExitCase.employee_id == employee.employee_id)
        .order_by(ExitCase.created_at.desc())
        .first()
    )
    mgr_name = ""
    if employee.manager_employee_id:
        mgr = db.query(Employee).filter(Employee.employee_id == employee.manager_employee_id).first()
        if mgr:
            mgr_name = mgr.name

    today_str = date.today().isoformat()
    lwd = employee.date_of_exit or (exit_case.last_working_date if exit_case else None)

    return {
        "employee.name": employee.name or "",
        "employee.employee_id": employee.employee_id or "",
        "employee.employee_number": employee.employee_number or "",
        "employee.work_email": employee.work_email or "",
        "employee.department": employee.department or "",
        "employee.designation": employee.designation or "",
        "employee.date_of_joining": employee.date_of_joining.isoformat() if employee.date_of_joining else "",
        "employee.date_of_exit": lwd.isoformat() if lwd else "",
        "employee.employment_status": employee.employment_status or "",
        "employee.manager_name": mgr_name,
        "profile.phone_number": (prof.phone_number or "") if prof else "",
        "profile.personal_email": (prof.personal_email or "") if prof else "",
        "profile.current_address": (prof.current_address or "") if prof else "",
        "profile.permanent_address": (prof.permanent_address or "") if prof else "",
        "profile.blood_group": (prof.blood_group or "") if prof else "",
        "exit.resignation_date": exit_case.resignation_date.isoformat() if (exit_case and exit_case.resignation_date) else "",
        "exit.last_working_date": exit_case.last_working_date.isoformat() if (exit_case and exit_case.last_working_date) else "",
        "company.company_name": comp.company_name or settings.COMPANY_NAME,
        "company.company_address": comp.company_address or "",
        "company.company_email": comp.company_email or "",
        "company.company_phone": comp.company_phone or "",
        "company.company_website": comp.company_website or "",
        "company.default_signatory_name": comp.default_signatory_name or "HR Director",
        "company.default_signatory_designation": comp.default_signatory_designation or "Authorized Signatory",
        "system.issue_date": today_str,
        "system.document_number": document_number,
    }


def render_docx_with_docxtpl(
    template_path: str,
    context: Dict[str, Any],
    output_docx_path: str,
) -> Tuple[str, List[str]]:
    """Render a Word .docx template from Neon Object Storage or legacy local path."""
    safe_context = {k: ("" if v is None else str(v)) for k, v in context.items()}
    try:
        with materialize_storage_ref(template_path, suffix=".docx") as local_tpl:
            tpl = DocxTemplate(local_tpl)
            env = SandboxedEnvironment(autoescape=False)
            tpl.render(safe_context, jinja_env=env)
            tpl.save(output_docx_path)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Template file not found in persistent storage. Re-upload the original DOCX to restore it.",
        ) from exc

    with open(output_docx_path, "rb") as f:
        data = f.read()
    checksum = hashlib.sha256(data).hexdigest()

    # Extract rendered preview text lines
    doc = PythonDocxDocument(output_docx_path)
    lines: List[str] = [p.text for p in doc.paragraphs if p.text.strip()]
    for tbl in doc.tables:
        for row in tbl.rows:
            vals = [c.text.strip() for c in row.cells if c.text.strip()]
            if vals:
                lines.append(" | ".join(vals))
    return checksum, lines


def _find_libreoffice_binary() -> Optional[str]:
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/usr/bin/soffice",
        "/usr/bin/libreoffice",
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def _has_ms_word_windows() -> bool:
    if os.name != "nt":
        return False
    return any(
        os.path.isfile(p)
        for p in (
            r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
            r"C:\Program Files\Microsoft Office\Office16\WINWORD.EXE",
        )
    )


def validate_pdf_file(pdf_path: str) -> Tuple[str, int]:
    """Strictly verify generated PDF exists, has %PDF header, >=1 readable page, and return (sha256, pages)."""
    if not pdf_path or not os.path.isfile(pdf_path):
        raise RuntimeError("PDF conversion produced no output file.")
    size = os.path.getsize(pdf_path)
    if size < 100:
        raise RuntimeError(f"Generated PDF file is empty or truncated ({size} bytes).")
    with open(pdf_path, "rb") as f:
        raw = f.read()
    if not raw.startswith(b"%PDF-"):
        raise RuntimeError("Generated output file does not have a valid %PDF- header.")
    try:
        reader = PdfReader(io.BytesIO(raw))
        page_count = len(reader.pages)
        if page_count < 1:
            raise RuntimeError("Generated PDF has zero pages.")
        # Touch first page text extraction to verify readability
        _ = reader.pages[0].extract_text()
    except Exception as exc:
        raise RuntimeError(f"Generated PDF failed integrity verification: {exc}")
    return hashlib.sha256(raw).hexdigest(), page_count


def convert_docx_to_pdf(docx_path: str, output_pdf_path: str) -> Tuple[str, int, str]:
    """Convert DOCX to PDF preserving 100% Word layout via LibreOffice headless or Microsoft Word COM.

    Returns (pdf_sha256, page_count, converter_used).
    """
    abs_docx = os.path.abspath(docx_path)
    abs_pdf = os.path.abspath(output_pdf_path)
    os.makedirs(os.path.dirname(abs_pdf), exist_ok=True)

    # 1. Prefer LibreOffice headless if available (cross-platform: Linux/Render/Docker/Windows)
    soffice = _find_libreoffice_binary()
    if soffice:
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = [
                soffice,
                "--headless",
                "--nologo",
                "--nofirststartwizard",
                "--convert-to",
                "pdf",
                "--outdir",
                tmpdir,
                abs_docx,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            base_pdf = os.path.splitext(os.path.basename(abs_docx))[0] + ".pdf"
            produced = os.path.join(tmpdir, base_pdf)
            if proc.returncode == 0 and os.path.isfile(produced):
                shutil.move(produced, abs_pdf)
                sha, pages = validate_pdf_file(abs_pdf)
                return sha, pages, "libreoffice"
            logger.warning("LibreOffice conversion failed: %s", proc.stderr)

    # 2. Native Microsoft Word COM automation on Windows (pixel-exact Word rendering)
    if _has_ms_word_windows():
        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            "$word = $null; $doc = $null; "
            "try { "
            "  $word = New-Object -ComObject Word.Application; "
            "  $word.Visible = $false; "
            "  $word.DisplayAlerts = 0; "
            f"  $doc = $word.Documents.Open('{abs_docx.replace(chr(39), chr(39)*2)}', $false, $true); "
            f"  $doc.ExportAsFixedFormat('{abs_pdf.replace(chr(39), chr(39)*2)}', 17); "
            "} finally { "
            "  if ($doc -ne $null) { $doc.Close($false) | Out-Null }; "
            "  if ($word -ne $null) { $word.Quit() | Out-Null }; "
            "}"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=90,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Microsoft Word PDF export failed: {proc.stderr.strip() or proc.stdout.strip()}")
        sha, pages = validate_pdf_file(abs_pdf)
        return sha, pages, "ms_word_com"

    raise RuntimeError(
        "No DOCX-to-PDF converter is available on this host. Install LibreOffice (soffice) or Microsoft Word."
    )


def execute_document_generation_job(doc_id: int, actor_user_id: Optional[int], actor_username: str) -> None:
    """Background worker task: render DOCX via docxtpl, convert to PDF, validate PDF, and update DB status."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == doc_id).first()
        if not doc:
            return
        doc.job_status = "PROCESSING"
        doc.job_error = None
        db.commit()

        tpl = db.query(DocumentTemplate).filter(DocumentTemplate.id == doc.template_id).first()
        if not tpl:
            raise RuntimeError("Associated Word template no longer exists.")

        values = json.loads(doc.placeholder_values) if doc.placeholder_values else {}
        safe_num = re.sub(r"[^A-Za-z0-9_-]", "_", doc.document_number)
        uid = uuid.uuid4().hex[:8]
        year_seg = str(date.today().year)
        docx_filename = f"{safe_num}_{uid}.docx"
        pdf_filename = f"{safe_num}_{uid}.pdf"

        with tempfile.TemporaryDirectory(prefix="hrms_docgen_") as tmpdir:
            tmp_docx = os.path.join(tmpdir, docx_filename)
            tmp_pdf = os.path.join(tmpdir, pdf_filename)

            docx_sha, _ = render_docx_with_docxtpl(tpl.storage_path, values, tmp_docx)
            pdf_sha, page_count, converter = convert_docx_to_pdf(tmp_docx, tmp_pdf)

            with open(tmp_docx, "rb") as df:
                docx_bytes = df.read()
            with open(tmp_pdf, "rb") as pf:
                pdf_bytes = pf.read()

        docx_ref = write_storage_object(
            docx_bytes,
            f"hrms/generated_letters/{year_seg}/{docx_filename}",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        pdf_ref = write_storage_object(
            pdf_bytes,
            f"hrms/generated_letters/{year_seg}/{pdf_filename}",
            "application/pdf",
        )

        now = datetime.now(timezone.utc)
        doc.docx_storage_path = docx_ref
        doc.pdf_storage_path = pdf_ref
        doc.pdf_sha256_checksum = pdf_sha
        doc.stored_filename = pdf_filename
        doc.storage_path = pdf_ref
        doc.mime_type = "application/pdf"
        doc.sha256_checksum = pdf_sha
        doc.status = "ISSUED"
        doc.job_status = "COMPLETED"
        doc.job_error = None
        doc.issued_at = now

        db.add(
            DocumentAuditLog(
                document_id=doc.id,
                template_id=tpl.id,
                action="PDF_GENERATED",
                performed_by_user_id=actor_user_id,
                performed_by_username=actor_username,
                additional_details=json.dumps({
                    "document_number": doc.document_number,
                    "template_version": doc.template_version,
                    "converter": converter,
                    "pages": page_count,
                    "docx_sha256": docx_sha,
                    "pdf_sha256": pdf_sha,
                }),
            )
        )
        if doc.employee_id:
            db.add(
                Notification(
                    recipient_role="EMPLOYEE",
                    recipient_id=doc.employee_id,
                    event_type="LETTER_ISSUED",
                    title=f"Official Document Issued: {doc.document_type.replace('_', ' ').title()}",
                    message=f"HR has issued your {doc.document_type.replace('_', ' ')} ({doc.document_number}) as PDF. You can download it from My Profile or My Documents.",
                    related_entity_type="GENERATED_DOCUMENT",
                    related_entity_id=str(doc.id),
                )
            )
        db.commit()
    except Exception as exc:
        logger.error("PDF generation job failed for document %s: %s", doc_id, exc)
        db.rollback()
        doc = db.query(GeneratedDocument).filter(GeneratedDocument.id == doc_id).first()
        if doc:
            doc.job_status = "FAILED"
            doc.job_error = str(exc)[:1000]
            db.add(
                DocumentAuditLog(
                    document_id=doc.id,
                    template_id=doc.template_id,
                    action="PDF_GENERATION_FAILED",
                    performed_by_user_id=actor_user_id,
                    performed_by_username=actor_username,
                    additional_details=json.dumps({"error": str(exc)[:500]}),
                )
            )
            db.commit()
    finally:
        db.close()


def enqueue_pdf_generation_job(doc_id: int, actor_user_id: Optional[int], actor_username: str, sync: bool = False) -> None:
    """Submit PDF conversion to bounded background worker (or run synchronously when requested)."""
    if sync or os.getenv("TESTING") == "1":
        execute_document_generation_job(doc_id, actor_user_id, actor_username)
    else:
        _pdf_executor.submit(execute_document_generation_job, doc_id, actor_user_id, actor_username)
