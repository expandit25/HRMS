"""Safe DOCX Company Letterhead Template Validation & Letter Generation Service.

Security rules (Cybersecurity Standard Section 10 & DOC-01):
- Only valid .docx archives (PK ZIP with word/document.xml); rejects .docm / VBA macros.
- Rejects XML external entity declarations (<!ENTITY, <!DOCTYPE) and dangerous expression syntax.
- Strict allowlist of template placeholders; never executes template-supplied code.
- Preserves uploaded company letterhead logo, header, footer, layout, and embeds uploaded authority signature image.
"""
import hashlib
import io
import json
import os
import re
import uuid
import zipfile
from contextlib import ExitStack
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from docx import Document
from docx.shared import Inches, Pt
from fastapi import HTTPException, UploadFile

from app.config import settings
from app.services.object_storage import (
    list_storage_keys,
    materialize_storage_ref,
    object_storage_enabled,
    read_storage_ref,
    storage_ref_exists,
    write_storage_object,
)
from app.services.letter_templates_catalog import (
    ALL_SUPPORTED_PLACEHOLDERS,
    BUILTIN_TEMPLATES,
    LETTER_TYPE_LABELS,
)

ALLOWED_DOCUMENT_TYPES = set(LETTER_TYPE_LABELS.keys())

ALLOWED_PLACEHOLDERS = {
    "employee_name",
    "employee_id",
    "designation",
    "department",
    "joining_date",
    "last_working_date",
    "employment_type",
    "letter_date",
    "document_number",
    "authorized_signatory",
    "company_name",
    "work_email",
    "internship_duration",
    "recommendation_text",
    "referee_name",
    "signature_image",
    "certificate_number",
    "start_date",
    "end_date",
    "duration",
    "signatory_name",
    "signatory_designation",
} | ALL_SUPPORTED_PLACEHOLDERS

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_DANGEROUS_PATTERNS = (
    "<!entity",
    "<!doctype",
    "{%",
    "${",
    "{{__",
    "__import__",
    "eval(",
    "exec(",
    "<script",
)

ALLOWED_SIG_MIMES = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
}


def templates_root() -> str:
    root = os.path.abspath(os.path.join(settings.STORAGE_DIR, "letter_templates"))
    os.makedirs(root, exist_ok=True)
    return root


def generated_letters_root() -> str:
    root = os.path.abspath(os.path.join(settings.STORAGE_DIR, "generated_letters"))
    os.makedirs(root, exist_ok=True)
    return root


def signatures_root() -> str:
    root = os.path.abspath(os.path.join(settings.STORAGE_DIR, "letter_signatures"))
    os.makedirs(root, exist_ok=True)
    return root


def _signatures_index_path() -> str:
    return os.path.join(signatures_root(), "signatures.json")


def list_authority_signatures() -> List[Dict[str, str]]:
    """List authority signatures from Neon Object Storage (or local fallback in dev)."""
    if object_storage_enabled():
        items: List[Dict[str, str]] = []
        for metadata_key in list_storage_keys("hrms/letter_signatures/metadata/"):
            try:
                item = json.loads(read_storage_ref(metadata_key).decode("utf-8"))
                storage_ref = item.get("storage_path")
                if storage_ref and storage_ref_exists(storage_ref):
                    items.append(item)
            except Exception:
                continue
        return sorted(items, key=lambda item: item.get("created_at", ""), reverse=True)

    idx_path = _signatures_index_path()
    if not os.path.isfile(idx_path):
        return []
    try:
        with open(idx_path, "r", encoding="utf-8") as f:
            items = json.load(f)
        return [item for item in items if os.path.isfile(item.get("storage_path", ""))]
    except Exception:
        return []


def get_signature_by_id(signature_id: Optional[str]) -> Optional[Dict[str, str]]:
    if not signature_id:
        return None
    for item in list_authority_signatures():
        if item.get("id") == signature_id:
            return item
    return None


def save_authority_signature(
    file: UploadFile,
    signatory_name: str,
    signatory_designation: str,
) -> Dict[str, str]:
    """Validate PNG/JPEG authority signature image and store in private persistent storage."""
    content = file.file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Signature image cannot be empty.")
    if len(content) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Signature image must be smaller than 2MB.")

    ext = None
    mime_type = None
    for mime, sig in ALLOWED_SIG_MIMES.items():
        if content.startswith(sig):
            mime_type = mime
            ext = ".png" if mime == "image/png" else ".jpg"
            break
    if not ext or not mime_type:
        raise HTTPException(status_code=400, detail="Only valid PNG or JPG/JPEG signature images are permitted.")

    sig_id = uuid.uuid4().hex[:12]
    stored_name = f"sig_{sig_id}{ext}"
    record = {
        "id": sig_id,
        "signatory_name": signatory_name.strip(),
        "signatory_designation": signatory_designation.strip(),
        "original_filename": os.path.basename(file.filename or stored_name),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    if object_storage_enabled():
        file_key = f"hrms/letter_signatures/files/{stored_name}"
        metadata_key = f"hrms/letter_signatures/metadata/{sig_id}.json"
        record["storage_path"] = write_storage_object(content, file_key, mime_type)
        write_storage_object(
            json.dumps(record, ensure_ascii=False).encode("utf-8"),
            metadata_key,
            "application/json",
        )
    else:
        target_path = os.path.join(signatures_root(), stored_name)
        with open(target_path, "wb") as f:
            f.write(content)
        record["storage_path"] = target_path
        existing = list_authority_signatures()
        existing.insert(0, record)
        with open(_signatures_index_path(), "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2)

    return {
        "id": record["id"],
        "signatory_name": record["signatory_name"],
        "signatory_designation": record["signatory_designation"],
        "original_filename": record["original_filename"],
    }


def _extract_docx_text(doc: Document) -> str:
    parts: List[str] = []
    for p in doc.paragraphs:
        parts.append(p.text)
    for tbl in doc.tables:
        for row in tbl.rows:
            for cell in row.cells:
                parts.append(cell.text)
    for sec in doc.sections:
        for p in sec.header.paragraphs:
            parts.append(p.text)
        for tbl in sec.header.tables:
            for row in tbl.rows:
                for cell in row.cells:
                    parts.append(cell.text)
        for p in sec.footer.paragraphs:
            parts.append(p.text)
        for tbl in sec.footer.tables:
            for row in tbl.rows:
                for cell in row.cells:
                    parts.append(cell.text)
    return "\n".join(parts)


def validate_and_store_template(file: UploadFile, document_type: str) -> Tuple[str, str, str, str, List[str]]:
    """Validate uploaded DOCX letterhead template and store under random UUID filename."""
    orig_name = os.path.basename(file.filename or "template.docx")
    ext = os.path.splitext(orig_name)[1].lower()
    if ext != ".docx":
        raise HTTPException(
            status_code=400,
            detail="Only .docx letterhead templates are permitted (macro-enabled .docm files are rejected).",
        )

    content = file.file.read()
    size = len(content)
    max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    if size == 0:
        raise HTTPException(status_code=400, detail="Uploaded template cannot be empty.")
    if size > max_bytes:
        raise HTTPException(status_code=400, detail=f"Template exceeds maximum limit of {settings.MAX_FILE_SIZE_MB}MB.")
    if not content.startswith(b"PK\x03\x04"):
        raise HTTPException(status_code=400, detail="Invalid DOCX archive signature.")

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            names = set(zf.namelist())
            if "word/document.xml" not in names:
                raise HTTPException(status_code=400, detail="Invalid DOCX structure: missing word/document.xml.")
            if any("vbaproject" in n.lower() or n.lower().endswith(".bin") for n in names):
                raise HTTPException(status_code=400, detail="Macro-enabled or binary-embedded templates are prohibited.")
            for name in names:
                if name.endswith(".xml") or name.endswith(".rels"):
                    raw_xml = zf.read(name).decode("utf-8", errors="ignore").lower()
                    for bad in _DANGEROUS_PATTERNS:
                        if bad in raw_xml:
                            raise HTTPException(
                                status_code=400,
                                detail="Template rejected: disallowed expression or XML directive detected.",
                            )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Unable to parse DOCX archive safely.")

    try:
        doc = Document(io.BytesIO(content))
        full_text = _extract_docx_text(doc)
    except Exception:
        raise HTTPException(status_code=400, detail="Corrupted or unreadable DOCX document.")

    lower_text = full_text.lower()
    for bad in _DANGEROUS_PATTERNS:
        if bad in lower_text:
            raise HTTPException(status_code=400, detail="Template rejected: unexpected executable expression detected.")

    found = sorted(set(_PLACEHOLDER_RE.findall(full_text)))
    disallowed = [p for p in found if p not in ALLOWED_PLACEHOLDERS]
    if disallowed:
        raise HTTPException(
            status_code=400,
            detail=f"Template contains unsupported placeholder(s): {', '.join(disallowed)}.",
        )

    checksum = hashlib.sha256(content).hexdigest()
    stored_name = f"tpl_{document_type.lower()}_{uuid.uuid4().hex}.docx"
    object_key = f"hrms/letter_templates/{stored_name}"
    storage_ref = write_storage_object(
        content,
        object_key,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    return orig_name, stored_name, storage_ref, checksum, found


def _sub_text(text: str, values: Dict[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: str(values.get(m.group(1), "")), text)


def _replace_in_paragraph(paragraph, values: Dict[str, str], signature_path: Optional[str] = None) -> None:
    if "{{" not in paragraph.text:
        return
    if "{{signature_image}}" in paragraph.text and signature_path and os.path.isfile(signature_path):
        paragraph.text = paragraph.text.replace("{{signature_image}}", "").strip()
        run = paragraph.add_run()
        run.add_picture(signature_path, width=Inches(1.6))
        return
    replaced = _PLACEHOLDER_RE.sub(lambda m: str(values.get(m.group(1), m.group(0))), paragraph.text)
    if replaced != paragraph.text:
        if paragraph.runs:
            paragraph.runs[0].text = replaced
            for run in paragraph.runs[1:]:
                run.text = ""
        else:
            paragraph.text = replaced


def _append_builtin_body(
    doc: Document,
    document_type: str,
    values: Dict[str, str],
    signature_path: Optional[str] = None,
) -> List[str]:
    """Append the structured Expandit official letter body onto a letterhead DOCX."""
    blocks = BUILTIN_TEMPLATES.get(document_type, [])
    preview_lines: List[str] = []
    num_idx = 0

    for kind, content in blocks:
        if kind != "num":
            num_idx = 0

        if kind == "heading":
            text = _sub_text(content, values)
            p = doc.add_paragraph()
            r = p.add_run(text)
            r.bold = True
            r.font.size = Pt(13)
            preview_lines.append(text)
        elif kind == "bold":
            text = _sub_text(content, values)
            p = doc.add_paragraph()
            r = p.add_run(text)
            r.bold = True
            r.font.size = Pt(10.5)
            preview_lines.append(text)
        elif kind == "para":
            text = _sub_text(content, values)
            p = doc.add_paragraph(text)
            for run in p.runs:
                run.font.size = Pt(10.5)
            preview_lines.append(text)
        elif kind == "bullet":
            text = _sub_text(content, values)
            p = doc.add_paragraph(f"•  {text}")
            for run in p.runs:
                run.font.size = Pt(10.5)
            preview_lines.append(f"• {text}")
        elif kind == "num":
            num_idx += 1
            text = _sub_text(content, values)
            p = doc.add_paragraph(f"{num_idx}. {text}")
            for run in p.runs:
                run.font.size = Pt(10.5)
            preview_lines.append(f"{num_idx}. {text}")
        elif kind == "table":
            tbl = doc.add_table(rows=len(content), cols=len(content[0]))
            tbl.style = "Table Grid"
            for r_i, row in enumerate(content):
                row_texts = []
                for c_i, cell_text in enumerate(row):
                    val = _sub_text(cell_text, values)
                    cell_p = tbl.cell(r_i, c_i).paragraphs[0]
                    run = cell_p.add_run(val)
                    if r_i == 0:
                        run.bold = True
                    run.font.size = Pt(10)
                    row_texts.append(val)
                preview_lines.append(" | ".join(row_texts))
        elif kind == "signature_block":
            if signature_path and os.path.isfile(signature_path):
                p = doc.add_paragraph()
                p.add_run().add_picture(signature_path, width=Inches(1.6))
                preview_lines.append("[Authorized Signature Image Attached]")
            else:
                doc.add_paragraph("\n")
                preview_lines.append("[Signature Space]")

    return preview_lines


def _expand_placeholder_aliases(values: Dict[str, str]) -> Dict[str, str]:
    """Ensure equivalent placeholder names all receive the filled value so no tag is left blank."""
    out = {k: str(v) for k, v in (values or {}).items() if v is not None}
    alias_groups = [
        ("certificate_number", "document_number", "reference_number"),
        ("start_date", "joining_date", "probation_start_date"),
        ("end_date", "internship_end_date", "last_working_date"),
        ("duration", "internship_duration", "employment_duration"),
        ("signatory_name", "authorized_signatory_name", "authorized_signatory"),
        ("signatory_designation", "authorized_signatory_designation"),
        ("intern_name", "employee_name", "recipient_name"),
        ("internship_role", "designation"),
        ("company_name", "company_legal_name"),
        ("intern_email", "candidate_email", "work_email"),
        ("intern_address", "employee_address", "candidate_address"),
    ]
    for group in alias_groups:
        val = ""
        for k in group:
            if out.get(k, "").strip():
                val = out[k].strip()
                break
        if val:
            for k in group:
                if not out.get(k, "").strip():
                    out[k] = val
    return out


def _insert_signature_near_signatory(doc: Document, signature_path: str) -> bool:
    """Place signature image cleanly above 'AUTHORISED SIGNATORY' / 'AUTHORIZED SIGNATORY' if present."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    targets = ("authorised signatory", "authorized signatory")
    # 1. Search inside tables first (most official letterheads use a 2-col seal/signatory table)
    for tbl in doc.tables:
        for row in tbl.rows:
            for cell in row.cells:
                paras = cell.paragraphs
                for idx, p in enumerate(paras):
                    if any(t in p.text.lower() for t in targets):
                        # If a signature line (e.g. ______) sits directly above the label, place image above that line
                        anchor = paras[idx - 1] if idx > 0 and set(paras[idx - 1].text.strip()) <= {"_", "-", "—", " "} and paras[idx - 1].text.strip() else p
                        sig_p = anchor.insert_paragraph_before()
                        sig_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                        sig_p.add_run().add_picture(signature_path, width=Inches(1.4))
                        return True
    # 2. Search top-level paragraphs
    for p in doc.paragraphs:
        if any(t in p.text.lower() for t in targets):
            sig_p = p.insert_paragraph_before()
            sig_p.alignment = p.alignment
            sig_p.add_run().add_picture(signature_path, width=Inches(1.4))
            return True
    return False


def render_letter_bytes(
    template_path: str,
    values: Dict[str, str],
    document_type: Optional[str] = None,
    signature_path: Optional[str] = None,
) -> Tuple[bytes, List[str]]:
    """Render DOCX bytes & plain preview lines from Neon Object Storage or legacy local file."""
    try:
        with ExitStack() as stack:
            local_tpl = stack.enter_context(materialize_storage_ref(template_path, suffix=".docx"))
            local_sig = None
            if signature_path:
                sig_suffix = os.path.splitext(signature_path)[1] or ".png"
                local_sig = stack.enter_context(materialize_storage_ref(signature_path, suffix=sig_suffix))

            values = _expand_placeholder_aliases(values)
            doc = Document(local_tpl)
            body_text = "\n".join(p.text for p in doc.paragraphs).strip()
            has_body_content = bool(body_text or doc.tables)

            # Always substitute header/footer placeholders (e.g., company address/date if present)
            for sec in doc.sections:
                for p in sec.header.paragraphs:
                    _replace_in_paragraph(p, values, local_sig)
                for tbl in sec.header.tables:
                    for row in tbl.rows:
                        for cell in row.cells:
                            for p in cell.paragraphs:
                                _replace_in_paragraph(p, values, local_sig)
                for p in sec.footer.paragraphs:
                    _replace_in_paragraph(p, values, local_sig)
                for tbl in sec.footer.tables:
                    for row in tbl.rows:
                        for cell in row.cells:
                            for p in cell.paragraphs:
                                _replace_in_paragraph(p, values, local_sig)

            preview_lines: List[str] = []
            if has_body_content:
                for p in doc.paragraphs:
                    _replace_in_paragraph(p, values, local_sig)
                    if p.text.strip():
                        preview_lines.append(p.text)
                for tbl in doc.tables:
                    for row in tbl.rows:
                        row_vals = []
                        for cell in row.cells:
                            for p in cell.paragraphs:
                                _replace_in_paragraph(p, values, local_sig)
                            if cell.text.strip():
                                row_vals.append(cell.text.strip())
                        if row_vals:
                            preview_lines.append(" | ".join(row_vals))
                if local_sig and os.path.isfile(local_sig) and "{{signature_image}}" not in body_text:
                    placed = _insert_signature_near_signatory(doc, local_sig)
                    if not placed:
                        p = doc.add_paragraph()
                        p.add_run().add_picture(local_sig, width=Inches(1.5))
                    preview_lines.append("[Authorized Signature Image Attached]")
            elif document_type and document_type in BUILTIN_TEMPLATES:
                preview_lines = _append_builtin_body(doc, document_type, values, local_sig)

            buf = io.BytesIO()
            doc.save(buf)
            return buf.getvalue(), preview_lines
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Required letterhead template or authority signature file was not found in persistent storage. Re-upload the original DOCX/image to restore it.",
        ) from exc


def render_letter_from_template(
    template_path: str,
    values: Dict[str, str],
    document_number: str,
    document_type: Optional[str] = None,
    signature_path: Optional[str] = None,
) -> Tuple[str, str, str]:
    """Render and persist an immutable DOCX letter in Neon Object Storage."""
    data, _ = render_letter_bytes(
        template_path=template_path,
        values=values,
        document_type=document_type,
        signature_path=signature_path,
    )
    checksum = hashlib.sha256(data).hexdigest()

    safe_doc_num = re.sub(r"[^A-Za-z0-9_-]", "_", document_number)
    stored_name = f"{safe_doc_num}_{uuid.uuid4().hex[:8]}.docx"
    object_key = f"hrms/generated_letters/{stored_name}"
    storage_ref = write_storage_object(
        data,
        object_key,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    return stored_name, storage_ref, checksum
