"""Comprehensive unit & API integration tests for Neon Object Storage (mocked S3)."""
import hashlib
import io
import os
import uuid
from datetime import date, timedelta

import pytest
from docx import Document as DocxDocument
from fastapi.testclient import TestClient

from app.auth import create_access_token, get_password_hash
from app.database import SessionLocal
from app.main import app
from app.models import (
    AttendanceAttachment,
    DocumentTemplate,
    Employee,
    EmployeeDocument,
    GeneratedDocument,
    LeaveRequest,
    User,
)
from app.services import object_storage

client = TestClient(app)


class _FakeBody(io.BytesIO):
    def close(self):
        super().close()


class _FakePaginator:
    def __init__(self, fake):
        self.fake = fake

    def paginate(self, **kwargs):
        prefix = kwargs.get("Prefix", "")
        keys = [key for (_b, key) in self.fake.objects if key.startswith(prefix)]
        yield {"Contents": [{"Key": k} for k in keys]}


class _FakeS3:
    def __init__(self, fail_puts: bool = False):
        self.objects = {}
        self.fail_puts = fail_puts

    def put_object(self, **kwargs):
        if self.fail_puts:
            raise object_storage.ClientError(
                {"Error": {"Code": "InternalError", "Message": "Simulated S3 outage"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
                "PutObject",
            )
        self.objects[(kwargs["Bucket"], kwargs["Key"])] = {
            "Body": bytes(kwargs["Body"]),
            "ContentType": kwargs.get("ContentType", "application/octet-stream"),
            "ETag": f'"{hashlib.md5(bytes(kwargs["Body"])).hexdigest()}"',
        }

    def get_object(self, **kwargs):
        obj = self.objects.get((kwargs["Bucket"], kwargs["Key"]))
        if obj is None:
            raise object_storage.ClientError(
                {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "GetObject",
            )
        return {"Body": _FakeBody(obj["Body"]), "ContentType": obj["ContentType"]}

    def head_object(self, **kwargs):
        obj = self.objects.get((kwargs["Bucket"], kwargs["Key"]))
        if obj is None:
            raise object_storage.ClientError(
                {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "HeadObject",
            )
        return {"ContentLength": len(obj["Body"]), "ContentType": obj["ContentType"], "ETag": obj["ETag"]}

    def delete_object(self, **kwargs):
        self.objects.pop((kwargs["Bucket"], kwargs["Key"]), None)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return _FakePaginator(self)

    def generate_presigned_url(self, client_method, Params=None, ExpiresIn=300):
        return f"https://storage.example.invalid/{Params['Bucket']}/{Params['Key']}?X-Amz-Expires={ExpiresIn}"


def _configure_fake_s3(monkeypatch, fake: _FakeS3, env_mode: str = "production"):
    monkeypatch.setenv("ENVIRONMENT", env_mode)
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://storage.example.invalid")
    monkeypatch.setenv("AWS_REGION", "ap-southeast-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret-key")
    monkeypatch.setenv("S3_BUCKET_NAME", "expandit-hrms-documents")
    object_storage._s3_client_and_bucket.cache_clear()
    monkeypatch.setattr(object_storage, "boto3", type("Boto", (), {"client": staticmethod(lambda *a, **k: fake)}))


@pytest.fixture(autouse=True)
def _reset_s3_cache():
    object_storage._s3_client_and_bucket.cache_clear()
    yield
    object_storage._s3_client_and_bucket.cache_clear()


def _make_docx_bytes(text: str = "Offer for {{employee_name}} - {{document_number}}") -> bytes:
    d = DocxDocument()
    d.add_paragraph(text)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _make_minimal_png() -> bytes:
    import struct
    import zlib

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _admin_headers(db):
    admin = db.query(User).filter(User.role.in_(["SUPER_ADMIN", "ADMIN"])).first()
    tok = create_access_token({"sub": admin.username, "role": admin.role, "token_version": admin.token_version or 1})
    return {"Authorization": f"Bearer {tok}"}


def test_adapter_crud_head_checksum_presigned_and_list(monkeypatch):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)

    payload = b"docx-sample-content-2026"
    sha = hashlib.sha256(payload).hexdigest()
    key = "hrms/letter_templates/tpl_unit.docx"

    saved = object_storage.write_storage_object(
        payload, key, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert saved == key
    assert object_storage.storage_ref_exists(key)
    assert object_storage.read_storage_ref(key) == payload
    assert object_storage.verify_storage_checksum(key, sha)
    assert not object_storage.verify_storage_checksum(key, "0" * 64)

    meta = object_storage.head_storage_object(key)
    assert meta["size"] == len(payload)
    assert meta["storage"] == "neon_s3"

    url = object_storage.generate_presigned_download_url(key, expires_in=120, filename="offer.docx")
    assert url and "X-Amz-Expires=120" in url
    assert key in object_storage.list_storage_keys("hrms/letter_templates/")

    object_storage.delete_storage_ref(key)
    assert not object_storage.storage_ref_exists(key)
    with pytest.raises(FileNotFoundError):
        object_storage.read_storage_ref(key)


def test_production_fails_closed_when_s3_missing_or_incomplete(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    for name in ("AWS_ENDPOINT_URL_S3", "AWS_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "S3_BUCKET_NAME"):
        monkeypatch.delenv(name, raising=False)
    object_storage._s3_client_and_bucket.cache_clear()

    with pytest.raises(object_storage.StorageConfigurationError):
        object_storage.write_storage_object(b"x", "hrms/letter_templates/a.docx")

    # Partial config must also fail closed without leaking values
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://storage.example.invalid")
    object_storage._s3_client_and_bucket.cache_clear()
    with pytest.raises(object_storage.StorageConfigurationError) as exc_info:
        object_storage.write_storage_object(b"x", "hrms/letter_templates/a.docx")
    assert "AWS_ACCESS_KEY_ID" in str(exc_info.value)


def test_object_key_validation_rejects_traversal_and_bad_chars():
    for bad in ("hrms/../etc/passwd", "../outside.txt", "other/file.pdf", "hrms/a\\b.pdf", "hrms/bad\x00.pdf"):
        with pytest.raises(ValueError):
            object_storage.write_storage_object(b"x", bad)


def test_materialize_and_cleanup_temp_file(monkeypatch):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)
    key = "hrms/letter_templates/mat.docx"
    object_storage.write_storage_object(b"temporary-docx-bytes", key)

    with object_storage.materialize_storage_ref(key, suffix=".docx") as tmp_path:
        assert os.path.isfile(tmp_path)
        with open(tmp_path, "rb") as fh:
            assert fh.read() == b"temporary-docx-bytes"
    assert not os.path.exists(tmp_path)


def test_end_to_end_templates_signatures_letters_restore_and_delete_with_s3(monkeypatch):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)

    db = SessionLocal()
    try:
        hdr = _admin_headers(db)
        emp = db.query(Employee).filter(Employee.account_status == "ACTIVE").first()
        assert emp is not None

        docx_bytes = _make_docx_bytes("Dear {{employee_name}}, Ref {{document_number}}")

        # 1. Upload DOCX template -> stored in Neon S3
        up = client.post(
            "/api/hr/document-templates/upload",
            headers=hdr,
            data={"name": "S3 Offer Tpl", "document_type": "OFFER_LETTER", "target_audience": "BOTH", "activate_immediately": "true"},
            files={"file": ("offer_s3.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert up.status_code == 201, up.text
        tpl_id = up.json()["id"]

        tpl_row = db.query(DocumentTemplate).filter(DocumentTemplate.id == tpl_id).first()
        assert tpl_row.storage_path.startswith("hrms/letter_templates/")
        assert ("expandit-hrms-documents", tpl_row.storage_path) in fake.objects

        # 2. Download uploaded template via admin route
        dl_tpl = client.get(f"/api/documents/templates/{tpl_id}/download", headers=hdr)
        assert dl_tpl.status_code == 200
        assert dl_tpl.content == docx_bytes

        # 3. Upload authority signature PNG -> stored in Neon S3 with metadata manifest
        sig_res = client.post(
            "/api/hr/letters/signatures",
            headers=hdr,
            data={"signatory_name": "Ankit Raj", "signatory_designation": "Director"},
            files={"file": ("sig.png", _make_minimal_png(), "image/png")},
        )
        assert sig_res.status_code == 201, sig_res.text
        sig_id = sig_res.json()["id"]
        assert any(k.startswith("hrms/letter_signatures/files/") for (_b, k) in fake.objects)
        assert any(k == f"hrms/letter_signatures/metadata/{sig_id}.json" for (_b, k) in fake.objects)

        # 4. Generate draft -> preview -> approve & issue -> download from Neon S3
        dr = client.post(
            "/api/hr/letters/generate-draft",
            headers=hdr,
            json={
                "document_type": "OFFER_LETTER",
                "employee_id": emp.employee_id,
                "signature_id": sig_id,
                "field_values": {"employee_name": emp.name},
            },
        )
        assert dr.status_code == 201, dr.text
        letter_id = dr.json()["id"]

        prev = client.get(f"/api/hr/letters/{letter_id}/preview", headers=hdr)
        assert prev.status_code == 200, prev.text
        assert emp.name in " ".join(prev.json()["rendered_lines"])

        iss = client.post(f"/api/hr/letters/{letter_id}/approve-issue", headers=hdr, json={})
        assert iss.status_code == 200, iss.text
        db.expire_all()
        gen_row = db.query(GeneratedDocument).filter(GeneratedDocument.id == letter_id).first()
        assert gen_row.storage_path.startswith("hrms/generated_letters/")
        assert ("expandit-hrms-documents", gen_row.storage_path) in fake.objects

        dl_ltr = client.get(f"/api/hr/letters/{letter_id}/download", headers=hdr)
        assert dl_ltr.status_code == 200
        assert dl_ltr.content.startswith(b"PK\x03\x04")

        # 5. Simulate legacy missing local path on template -> preview returns 404, re-upload same DOCX restores row
        old_key = tpl_row.storage_path
        tpl_row.storage_path = "/opt/render/project/src/backend/storage/uploads/letter_templates/gone.docx"
        db.commit()
        missing_prev = client.get(f"/api/hr/letters/{letter_id}/preview", headers=hdr)
        assert missing_prev.status_code == 404

        restore = client.post(
            "/api/hr/document-templates/upload",
            headers=hdr,
            data={"name": "S3 Offer Tpl Restored", "document_type": "OFFER_LETTER", "target_audience": "BOTH", "activate_immediately": "true"},
            files={"file": ("offer_s3.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert restore.status_code == 201, restore.text
        assert restore.json()["id"] == tpl_id  # Preserved exact template ID & version!
        db.expire_all()
        tpl_row = db.query(DocumentTemplate).filter(DocumentTemplate.id == tpl_id).first()
        assert tpl_row.storage_path.startswith("hrms/letter_templates/")

        # 6. Delete letter & template -> removes objects from S3 cleanly
        gen_key = gen_row.storage_path
        del_l = client.delete(f"/api/hr/letters/{letter_id}", headers=hdr)
        assert del_l.status_code == 200
        assert ("expandit-hrms-documents", gen_key) not in fake.objects

        tpl_key = tpl_row.storage_path
        del_t = client.delete(f"/api/hr/document-templates/{tpl_id}", headers=hdr)
        assert del_t.status_code == 200
        assert ("expandit-hrms-documents", tpl_key) not in fake.objects
        object_storage.delete_storage_ref(old_key)
    finally:
        db.close()


def test_employee_documents_and_leave_attachments_use_s3_with_access_control(monkeypatch):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)

    db = SessionLocal()
    created_users = []
    created_doc_ids = []
    created_leave_ids = []
    try:
        emps = db.query(Employee).filter(Employee.account_status == "ACTIVE").limit(2).all()
        assert len(emps) >= 2
        emp_a, emp_b = emps[0], emps[1]

        def _ensure_user_for(emp_obj):
            if emp_obj.user_id:
                u = db.query(User).filter(User.id == emp_obj.user_id).first()
                if u:
                    return u
            u = User(
                username=f"s3test_{uuid.uuid4().hex[:8]}@example.com",
                email=f"s3test_{uuid.uuid4().hex[:8]}@example.com",
                password_hash=get_password_hash("StrongS3TestPass2026!"),
                role="EMPLOYEE",
                account_status="ACTIVE",
                token_version=1,
            )
            db.add(u)
            db.flush()
            emp_obj.user_id = u.id
            db.commit()
            created_users.append((u.id, emp_obj.employee_id))
            return u

        user_a = _ensure_user_for(emp_a)
        user_b = _ensure_user_for(emp_b)
        hdr_a = {"Authorization": f"Bearer {create_access_token({'sub': user_a.username, 'role': user_a.role, 'token_version': user_a.token_version or 1})}"}
        hdr_b = {"Authorization": f"Bearer {create_access_token({'sub': user_b.username, 'role': user_b.role, 'token_version': user_b.token_version or 1})}"}
        hdr_admin = _admin_headers(db)

        pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

        # 1. Employee A uploads personal document -> stored in Neon S3
        up = client.post(
            "/api/me/documents",
            headers=hdr_a,
            data={"category": "ID_PROOF", "title": "S3 Passport"},
            files={"file": ("passport.pdf", pdf_bytes, "application/pdf")},
        )
        assert up.status_code == 201, up.text
        doc_id = up.json()["id"]
        created_doc_ids.append(doc_id)

        edoc = db.query(EmployeeDocument).filter(EmployeeDocument.id == doc_id).first()
        assert edoc.storage_path.startswith("hrms/employee_documents/")
        assert ("expandit-hrms-documents", edoc.storage_path) in fake.objects

        # Owner can download; Employee B is denied (403/404); unauthenticated is denied (401)
        assert client.get(f"/api/me/documents/{doc_id}/download", headers=hdr_a).content == pdf_bytes
        assert client.get(f"/api/me/documents/{doc_id}/download", headers=hdr_b).status_code in (403, 404)
        assert client.get(f"/api/me/documents/{doc_id}/download").status_code == 401

        # 2. Employee A submits Medical Leave with attachment -> stored in Neon S3
        start_d = (date.today() + timedelta(days=40)).isoformat()
        lv = client.post(
            "/api/me/leaves",
            headers=hdr_a,
            data={"leave_type": "MEDICAL", "start_date": start_d, "end_date": start_d, "reason": "S3 medical cert"},
            files={"document": ("med.pdf", pdf_bytes, "application/pdf")},
        )
        assert lv.status_code == 200, lv.text
        leave_id = lv.json()["request_id"]
        created_leave_ids.append(leave_id)

        att = db.query(AttendanceAttachment).filter(AttendanceAttachment.leave_request_id == leave_id).first()
        assert att is not None and att.storage_path.startswith("hrms/attendance_attachments/")
        assert ("expandit-hrms-documents", att.storage_path) in fake.objects

        # Admin can download attachment; regular employee B is denied (403)
        att_dl = client.get(f"/api/attachments/{att.id}/download", headers=hdr_admin)
        assert att_dl.status_code == 200 and att_dl.content == pdf_bytes
        assert client.get(f"/api/attachments/{att.id}/download", headers=hdr_b).status_code == 403
    finally:
        for lid in created_leave_ids:
            db.query(AttendanceAttachment).filter(AttendanceAttachment.leave_request_id == lid).delete()
            db.query(LeaveRequest).filter(LeaveRequest.id == lid).delete()
        for did in created_doc_ids:
            db.query(EmployeeDocument).filter(EmployeeDocument.id == did).delete()
        for uid, eid in created_users:
            emp_row = db.query(Employee).filter(Employee.employee_id == eid).first()
            if emp_row and emp_row.user_id == uid:
                emp_row.user_id = None
            db.query(User).filter(User.id == uid).delete()
        db.commit()
        db.close()


def test_failed_s3_upload_does_not_create_orphaned_db_row(monkeypatch):
    fake = _FakeS3(fail_puts=True)
    _configure_fake_s3(monkeypatch, fake)

    db = SessionLocal()
    try:
        hdr = _admin_headers(db)
        before = db.query(DocumentTemplate).count()
        with pytest.raises(object_storage.ClientError):
            client.post(
                "/api/hr/document-templates/upload",
                headers=hdr,
                data={"name": "Fail Tpl", "document_type": "OFFER_LETTER", "target_audience": "BOTH", "activate_immediately": "false"},
                files={"file": ("fail.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
        db.expire_all()
        assert db.query(DocumentTemplate).count() == before
    finally:
        db.close()


def test_legacy_local_path_compatibility_and_migration_script(monkeypatch, tmp_path):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)

    from app.config import settings
    from scripts.migrate_local_files_to_neon import _migrate_one

    # Create a real legacy local file inside STORAGE_DIR
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "STORAGE_DIR", str(storage_dir))

    legacy_file = storage_dir / "legacy_doc.pdf"
    legacy_bytes = b"%PDF-1.4\nlegacy\n%%EOF\n"
    legacy_file.write_bytes(legacy_bytes)

    # Legacy local path remains readable even while S3 is enabled
    assert object_storage.storage_ref_exists(str(legacy_file))
    assert object_storage.read_storage_ref(str(legacy_file)) == legacy_bytes

    # Test migration helper dry-run & execute with SHA-256 verification (never deletes inside _migrate_one)
    st_dry, _, cleanup_dry = _migrate_one(str(legacy_file), "hrms/employee_documents/EMP1/legacy_doc.pdf", "application/pdf", dry_run=True)
    assert st_dry == "WOULD_MIGRATE" and cleanup_dry is None
    assert ("expandit-hrms-documents", "hrms/employee_documents/EMP1/legacy_doc.pdf") not in fake.objects

    st_exec, new_ref, cleanup_path = _migrate_one(str(legacy_file), "hrms/employee_documents/EMP1/legacy_doc.pdf", "application/pdf", dry_run=False)
    assert st_exec == "MIGRATED"
    assert new_ref == "hrms/employee_documents/EMP1/legacy_doc.pdf"
    assert cleanup_path == os.path.realpath(str(legacy_file))
    assert object_storage.read_storage_ref(new_ref) == legacy_bytes
    assert legacy_file.exists()  # _migrate_one NEVER deletes local source files

    # Path outside STORAGE_DIR must be rejected before reading or uploading
    outside_file = tmp_path / "outside_secret.pdf"
    outside_file.write_bytes(legacy_bytes)
    st_out, _, cleanup_out = _migrate_one(str(outside_file), "hrms/employee_documents/EMP1/outside.pdf", "application/pdf", dry_run=False)
    assert st_out == "REJECTED_OUTSIDE_ROOT" and cleanup_out is None
    assert ("expandit-hrms-documents", "hrms/employee_documents/EMP1/outside.pdf") not in fake.objects
    assert outside_file.exists()

    # Missing file inside STORAGE_DIR is reported as MISSING
    st_missing, _, _ = _migrate_one(str(storage_dir / "gone.pdf"), "hrms/employee_documents/EMP1/gone.pdf", "application/pdf", dry_run=True)
    assert st_missing == "MISSING"


def test_migration_db_commit_failure_retains_local_files_and_success_cleans_up_duplicates(monkeypatch, tmp_path):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)

    from app.config import settings
    import scripts.migrate_local_files_to_neon as mig

    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "STORAGE_DIR", str(storage_dir))

    shared_pdf = storage_dir / "shared_legacy.pdf"
    shared_bytes = b"%PDF-1.4\nshared\n%%EOF\n"
    shared_pdf.write_bytes(shared_bytes)

    db = SessionLocal()
    emp = db.query(Employee).filter(Employee.account_status == "ACTIVE").first()
    doc1 = EmployeeDocument(
        employee_id=emp.employee_id,
        category="ID_PROOF",
        title="MigTest1",
        original_filename="shared_legacy.pdf",
        stored_filename="shared_legacy_1.pdf",
        storage_path=str(shared_pdf),
        mime_type="application/pdf",
        file_size=len(shared_bytes),
        sha256_checksum=hashlib.sha256(shared_bytes).hexdigest(),
        verification_status="PENDING",
    )
    doc2 = EmployeeDocument(
        employee_id=emp.employee_id,
        category="EDUCATION",
        title="MigTest2",
        original_filename="shared_legacy.pdf",
        stored_filename="shared_legacy_2.pdf",
        storage_path=str(shared_pdf),  # Duplicate source path!
        mime_type="application/pdf",
        file_size=len(shared_bytes),
        sha256_checksum=hashlib.sha256(shared_bytes).hexdigest(),
        verification_status="PENDING",
    )
    db.add_all([doc1, doc2])
    db.commit()
    ids = [doc1.id, doc2.id]
    db.close()

    try:
        # 1. Simulate DB commit failure with --remove-local-after-verify -> local file MUST be retained
        real_session_local = mig.SessionLocal

        def _failing_session_factory():
            s = real_session_local()
            s.commit = lambda: (_ for _ in ()).throw(RuntimeError("Simulated DB commit failure"))
            return s

        monkeypatch.setattr(mig, "SessionLocal", _failing_session_factory)
        with pytest.raises(RuntimeError, match="Simulated DB commit failure"):
            mig.run_migration(dry_run=False, remove_local=True)
        assert shared_pdf.exists(), "Local file must NOT be deleted when DB commit fails!"

        # 2. Now allow real DB commit with --remove-local-after-verify -> both rows updated & duplicate source deleted once
        monkeypatch.setattr(mig, "SessionLocal", real_session_local)
        counts = mig.run_migration(dry_run=False, remove_local=True)
        assert counts["MIGRATED"] >= 2
        assert counts["LOCAL_DELETED"] >= 1
        assert not shared_pdf.exists(), "Verified local file should be removed only after DB commit succeeds"

        check_db = SessionLocal()
        try:
            for did in ids:
                row = check_db.query(EmployeeDocument).filter(EmployeeDocument.id == did).first()
                assert row.storage_path.startswith("hrms/employee_documents/")
                assert object_storage.read_storage_ref(row.storage_path) == shared_bytes
        finally:
            check_db.close()
    finally:
        clean_db = SessionLocal()
        clean_db.query(EmployeeDocument).filter(EmployeeDocument.id.in_(ids)).delete(synchronize_session=False)
        clean_db.commit()
        clean_db.close()


def test_legacy_authority_signature_migration_idempotent_and_missing(monkeypatch, tmp_path):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)

    import json as _json
    from app.config import settings
    from app.services.letter_service import list_authority_signatures
    import scripts.migrate_local_files_to_neon as mig

    storage_dir = tmp_path / "storage"
    sig_dir = storage_dir / "letter_signatures"
    sig_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "STORAGE_DIR", str(storage_dir))

    png_bytes = _make_minimal_png()
    sig_img = sig_dir / "sig_abc123.png"
    sig_img.write_bytes(png_bytes)

    idx_path = sig_dir / "signatures.json"
    idx_path.write_text(
        _json.dumps([
            {
                "id": "abc123",
                "signatory_name": "Ankit Raj",
                "signatory_designation": "Director",
                "original_filename": "ankit_sig.png",
                "storage_path": str(sig_img),
            }
        ]),
        encoding="utf-8",
    )

    # 1. First migration transfers image + metadata and cleans up after commit
    counts1 = mig.run_migration(dry_run=False, remove_local=True)
    assert counts1["MIGRATED"] >= 1
    assert ("expandit-hrms-documents", "hrms/letter_signatures/files/sig_abc123.png") in fake.objects
    assert ("expandit-hrms-documents", "hrms/letter_signatures/metadata/abc123.json") in fake.objects
    assert not sig_img.exists()
    assert not idx_path.exists()

    sigs = list_authority_signatures()
    assert len(sigs) == 1 and sigs[0]["id"] == "abc123" and sigs[0]["signatory_name"] == "Ankit Raj"

    # 2. Re-creating the same legacy index and running migration again is idempotent (no duplicates)
    sig_img.write_bytes(png_bytes)
    idx_path.write_text(
        _json.dumps([{"id": "abc123", "signatory_name": "Ankit Raj", "signatory_designation": "Director", "original_filename": "ankit_sig.png", "storage_path": str(sig_img)}]),
        encoding="utf-8",
    )
    counts2 = mig.run_migration(dry_run=False, remove_local=False)
    assert counts2["ALREADY_S3"] >= 1
    assert len(list_authority_signatures()) == 1

    # 3. Missing legacy signature file -> reported as MISSING and index retained
    idx_path.write_text(
        _json.dumps([{"id": "missing999", "signatory_name": "Missing Person", "signatory_designation": "HR", "original_filename": "gone.png", "storage_path": str(sig_dir / "gone.png")}]),
        encoding="utf-8",
    )
    counts3 = mig.run_migration(dry_run=False, remove_local=True)
    assert counts3["MISSING"] >= 1
    assert idx_path.exists(), "signatures.json must be retained when any entry is missing"


def test_legacy_signature_metadata_verification_and_malformed_index_preservation(monkeypatch, tmp_path):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)

    import json as _json
    from app.config import settings
    import scripts.migrate_local_files_to_neon as mig

    storage_dir = tmp_path / "storage"
    sig_dir = storage_dir / "letter_signatures"
    sig_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "STORAGE_DIR", str(storage_dir))

    png_bytes = _make_minimal_png()
    idx_path = sig_dir / "signatures.json"

    # Case 1: Existing Neon metadata with MISSING image + AVAILABLE local source -> restores image & updates metadata
    restore_img = sig_dir / "sig_rest01.png"
    restore_img.write_bytes(png_bytes)
    object_storage.write_storage_object(
        _json.dumps({
            "id": "rest01",
            "signatory_name": "Ankit Raj",
            "signatory_designation": "Director",
            "storage_path": "hrms/letter_signatures/files/sig_rest01.png",
        }).encode("utf-8"),
        "hrms/letter_signatures/metadata/rest01.json",
        "application/json",
    )
    idx_path.write_text(
        _json.dumps([{"id": "rest01", "signatory_name": "Ankit Raj", "signatory_designation": "Director", "storage_path": str(restore_img)}]),
        encoding="utf-8",
    )
    c1 = mig.run_migration(dry_run=False, remove_local=True)
    assert c1["MIGRATED"] >= 1
    assert object_storage.read_storage_ref("hrms/letter_signatures/files/sig_rest01.png") == png_bytes
    assert not restore_img.exists()
    assert not idx_path.exists()

    # Case 2: Existing Neon metadata with MISSING image + NO local source -> fails as MISSING, retains index
    object_storage.write_storage_object(
        _json.dumps({
            "id": "orph02",
            "signatory_name": "Orphan Signer",
            "signatory_designation": "VP",
            "storage_path": "hrms/letter_signatures/files/sig_orph02.png",
        }).encode("utf-8"),
        "hrms/letter_signatures/metadata/orph02.json",
        "application/json",
    )
    idx_path.write_text(
        _json.dumps([{"id": "orph02", "signatory_name": "Orphan Signer", "signatory_designation": "VP", "storage_path": str(sig_dir / "sig_orph02.png")}]),
        encoding="utf-8",
    )
    c2 = mig.run_migration(dry_run=False, remove_local=True)
    assert c2["MISSING"] >= 1
    assert idx_path.exists()

    # Case 3: Invalid metadata JSON in Neon -> fails as VERIFY_FAILED, retains local image and index
    bad_meta_img = sig_dir / "sig_badjson.png"
    bad_meta_img.write_bytes(png_bytes)
    object_storage.write_storage_object(b"{not-valid-json", "hrms/letter_signatures/metadata/badjson.json", "application/json")
    idx_path.write_text(
        _json.dumps([{"id": "badjson", "signatory_name": "Bad Meta", "signatory_designation": "HR", "storage_path": str(bad_meta_img)}]),
        encoding="utf-8",
    )
    c3 = mig.run_migration(dry_run=False, remove_local=True)
    assert c3["VERIFY_FAILED"] >= 1
    assert bad_meta_img.exists()
    assert idx_path.exists()

    # Case 4 & 5: Malformed string/null entry alongside a valid entry -> incomplete; ALL local files & index preserved
    good_img = sig_dir / "sig_good04.png"
    good_img.write_bytes(png_bytes)
    idx_path.write_text(
        _json.dumps([
            {"id": "good04", "signatory_name": "Valid Signer", "signatory_designation": "Lead", "storage_path": str(good_img)},
            "malformed-string-entry",
            None,
        ]),
        encoding="utf-8",
    )
    c4 = mig.run_migration(dry_run=False, remove_local=True)
    assert c4["VERIFY_FAILED"] >= 2
    assert good_img.exists(), "Valid local image must NOT be selectively deleted when signatures.json is incomplete"
    assert idx_path.exists(), "signatures.json must be preserved when any entry is malformed"


def test_doc_management_template_activation_existence_and_legacy_path_restriction(monkeypatch, tmp_path):
    fake = _FakeS3()
    _configure_fake_s3(monkeypatch, fake)

    db = SessionLocal()
    tpl_id = None
    try:
        hdr = _admin_headers(db)
        cats = client.get("/api/documents/categories", headers=hdr).json()
        cat_id = cats[0]["id"]
        docx_bytes = _make_docx_bytes("Hello {{employee_name}}")

        up = client.post(
            "/api/documents/templates",
            headers=hdr,
            data={"name": "Activation Check Tpl", "category_id": str(cat_id)},
            files={"file": ("act.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert up.status_code == 201, up.text
        body = up.json()
        tpl_id = body["template"]["id"] if "template" in body else body["id"]

        # 1. Existing Neon object -> activation succeeds (200) and download succeeds (200)
        act_ok = client.put(f"/api/documents/templates/{tpl_id}", headers=hdr, json={"is_active": True})
        assert act_ok.status_code == 200, act_ok.text
        act_body = act_ok.json()
        assert (act_body["template"] if "template" in act_body else act_body)["is_active"] is True
        dl_ok = client.get(f"/api/documents/templates/{tpl_id}/download", headers=hdr)
        assert dl_ok.status_code == 200 and dl_ok.content == docx_bytes

        # 2. Deactivate, remove object from Neon S3 -> activation must fail (404) and stay inactive
        deact = client.put(f"/api/documents/templates/{tpl_id}", headers=hdr, json={"is_active": False})
        assert deact.status_code == 200
        tpl_row = db.query(DocumentTemplate).filter(DocumentTemplate.id == tpl_id).first()
        fake.objects.pop(("expandit-hrms-documents", tpl_row.storage_path), None)

        act_missing = client.put(f"/api/documents/templates/{tpl_id}", headers=hdr, json={"is_active": True})
        assert act_missing.status_code == 404
        assert "missing" in act_missing.json()["detail"].lower()
        db.expire_all()
        assert db.query(DocumentTemplate).filter(DocumentTemplate.id == tpl_id).first().is_active is False

        # 3. Legacy local path outside STORAGE_DIR -> download blocked (404)
        outside_file = tmp_path / "outside_secret.docx"
        outside_file.write_bytes(docx_bytes)
        tpl_row = db.query(DocumentTemplate).filter(DocumentTemplate.id == tpl_id).first()
        tpl_row.storage_path = str(outside_file)
        db.commit()

        dl_outside = client.get(f"/api/documents/templates/{tpl_id}/download", headers=hdr)
        assert dl_outside.status_code == 404
    finally:
        if tpl_id:
            from app.models import DocumentAuditLog, DocumentTemplateField

            db.query(DocumentAuditLog).filter(DocumentAuditLog.template_id == tpl_id).delete()
            db.query(DocumentTemplateField).filter(DocumentTemplateField.template_id == tpl_id).delete()
            db.query(DocumentTemplate).filter(DocumentTemplate.id == tpl_id).delete()
            db.commit()
        db.close()
