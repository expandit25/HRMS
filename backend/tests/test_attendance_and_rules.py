import os
os.environ["TESTING"] = "1"
os.environ["ENVIRONMENT"] = "development"
os.environ["DEV_ADMIN_PASSWORD"] = "LocalDevAdmin@2026!"
os.environ["SECRET_KEY"] = "ci-test-secret-key-minimum-32-chars-long-strictly-for-testing"
import io
import pytest
from datetime import date, datetime, timezone, timedelta
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.main import app
from app.database import get_db, Base
from app.models import User, Employee, AttendanceRecord, LeaveRequest, WorkSchedule
from app.auth import get_password_hash, create_access_token
from app.services.export_service import sanitize_for_spreadsheet
from app.rate_limiter import reset_all_rate_limits

client = TestClient(app)
ADMIN_PASSWORD = os.getenv("DEV_ADMIN_PASSWORD", "LocalDevAdmin@2026!")

@pytest.fixture(autouse=True)
def clean_rate_limits():
    reset_all_rate_limits()
    yield
    reset_all_rate_limits()

def test_formula_injection_sanitization():
    assert sanitize_for_spreadsheet("=SUM(A1:A10)") == "'=SUM(A1:A10)"
    assert sanitize_for_spreadsheet("+cmd|' /C calc'!A0") == "'+cmd|' /C calc'!A0"
    assert sanitize_for_spreadsheet("-12345") == "'-12345"
    assert sanitize_for_spreadsheet("@mention") == "'@mention"
    assert sanitize_for_spreadsheet("Normal Text") == "Normal Text"

def test_health_endpoint():
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["company"] == "Expandit"

def test_security_headers_present():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("x-frame-options") == "DENY"
    assert "strict-origin-when-cross-origin" in response.headers.get("referrer-policy", "")
    assert "default-src" in response.headers.get("content-security-policy", "")

def test_admin_login():
    response = client.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD})
    assert response.status_code == 200
    data = response.json()
    assert "access_token" in data
    assert data["role"] == "ADMIN"

def test_admin_login_invalid_password_returns_generic_error():
    response = client.post("/api/auth/login", data={"username": "admin", "password": "WrongPassword@999"})
    assert response.status_code == 401
    assert response.json()["detail"] == "Incorrect username/email or password"

def test_login_rate_limiting_brute_force():
    # Attempt 5 wrong logins
    for _ in range(5):
        res = client.post("/api/auth/login", data={"username": "admin", "password": "WrongPassword@123"})
        assert res.status_code == 401
    
    # 6th attempt should be blocked with 429 Too Many Requests
    blocked_res = client.post("/api/auth/login", data={"username": "admin", "password": "WrongPassword@123"})
    assert blocked_res.status_code == 429
    assert "Too many failed login attempts" in blocked_res.json()["detail"]

def test_employee_portal_info():
    response = client.get("/api/attendance/portal/token_aarav_sharma_exp101_secure")
    assert response.status_code == 200
    data = response.json()
    assert data["employee_id"] == "EXP-101"
    assert data["name"] == "Aarav Sharma"
    assert "today_record" in data
    assert "monthly_target_hours" in data
    assert data["monthly_target_hours"] > 0
    assert data["monthly_target_hours"] % 8 == 0 or isinstance(data["monthly_target_hours"], float)

def test_idempotent_check_in_and_single_record():
    token = "token_sneha_kulkarni_exp104_secure"
    res1 = client.post(f"/api/attendance/portal/{token}/check-in", json={"day_type": "FULL_DAY"})
    assert res1.status_code == 200
    data1 = res1.json()
    assert data1["employee_id"] == "EXP-104"

    res2 = client.post(f"/api/attendance/portal/{token}/check-in", json={"day_type": "FULL_DAY"})
    assert res2.status_code == 200
    data2 = res2.json()
    assert data2["employee_id"] == "EXP-104"

def test_subsequent_checkout_updates_same_record():
    token = "token_sneha_kulkarni_exp104_secure"
    client.post(f"/api/attendance/portal/{token}/check-in", json={"day_type": "FULL_DAY"})
    res = client.post(f"/api/attendance/portal/{token}/check-out", json={})
    assert res.status_code == 200
    data = res.json()
    assert "check_out_time" in data
    assert data["check_out_time"] is not None

    res_repeat = client.post(f"/api/attendance/portal/{token}/check-out", json={})
    assert res_repeat.status_code == 200

def test_unauthorized_dashboard_access_blocked():
    res = client.get("/api/analytics/kpis")
    assert res.status_code in [401, 403]

    res2 = client.get("/api/employees/EXP-101/dashboard")
    assert res2.status_code in [401, 403]

def test_leave_submission_with_attachment():
    token = "token_vikram_singh_exp105_secure"
    fake_pdf = io.BytesIO(b"%PDF-1.4 sample content for automated test")
    
    tomorrow = (date.today() + timedelta(days=5)).isoformat()
    day_after = (date.today() + timedelta(days=6)).isoformat()

    files = {"document": ("test_cert.pdf", fake_pdf, "application/pdf")}
    data = {
        "leave_type": "MEDICAL",
        "start_date": tomorrow,
        "end_date": day_after,
        "reason": "Hospitalization recovery with certificate"
    }

    res = client.post(f"/api/leaves/portal/{token}/submit", data=data, files=files)
    assert res.status_code == 200
    res_data = res.json()
    assert res_data["status"] == "PENDING"
    assert "request_id" in res_data

def test_cl_leave_submission_without_attachment_succeeds():
    token = "token_vikram_singh_exp105_secure"
    d1 = (date.today() + timedelta(days=7)).isoformat()
    d2 = (date.today() + timedelta(days=8)).isoformat()

    data = {
        "leave_type": "CL",
        "start_date": d1,
        "end_date": d2,
        "reason": "Family function casual leave"
    }
    res = client.post(f"/api/leaves/portal/{token}/submit", data=data)
    assert res.status_code == 200
    res_data = res.json()
    assert res_data["status"] == "PENDING"
    assert "request_id" in res_data

def test_medical_leave_submission_without_attachment_fails():
    token = "token_vikram_singh_exp105_secure"
    d1 = (date.today() + timedelta(days=9)).isoformat()
    d2 = (date.today() + timedelta(days=10)).isoformat()

    data = {
        "leave_type": "MEDICAL",
        "start_date": d1,
        "end_date": d2,
        "reason": "Medical leave without attachment"
    }
    res = client.post(f"/api/leaves/portal/{token}/submit", data=data)
    assert res.status_code == 400
    assert "supporting document is mandatory for medical leave" in res.json()["detail"].lower()

def test_admin_reports_excel_and_csv():
    login_res = client.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD})
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    excel_res = client.get("/api/reports/company/excel", headers=headers)
    assert excel_res.status_code == 200
    assert "application/vnd.openxmlformats" in excel_res.headers["content-type"]

    csv_res = client.get("/api/reports/company/csv", headers=headers)
    assert csv_res.status_code == 200
    assert "text/csv" in csv_res.headers["content-type"]
    assert "Employee ID,Employee Name" in csv_res.text

def test_change_password_flow_and_session_invalidation():
    # Login admin
    login_res = client.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD})
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Wrong old password should fail
    bad_res = client.post("/api/auth/change-password", headers=headers, json={"old_password": "WrongPassword", "new_password": "NewSecretPass@123"})
    assert bad_res.status_code == 400

    # Short new password (< 9 chars) should fail
    short_res = client.post("/api/auth/change-password", headers=headers, json={"old_password": ADMIN_PASSWORD, "new_password": "Pass@12"})
    assert short_res.status_code == 400

    # Missing special char should fail
    no_special_res = client.post("/api/auth/change-password", headers=headers, json={"old_password": ADMIN_PASSWORD, "new_password": "Password123"})
    assert no_special_res.status_code == 400

    # Missing digit should fail
    no_digit_res = client.post("/api/auth/change-password", headers=headers, json={"old_password": ADMIN_PASSWORD, "new_password": "Password@!"})
    assert no_digit_res.status_code == 400

    # Successful change (>= 9 chars, letter, digit, special char)
    temp_pass = "TempSecretPass@123"
    ok_res = client.post("/api/auth/change-password", headers=headers, json={"old_password": ADMIN_PASSWORD, "new_password": temp_pass})
    assert ok_res.status_code == 200

    # Prior JWT token must now be rejected because token_version was incremented
    invalidated_res = client.get("/api/auth/me", headers=headers)
    assert invalidated_res.status_code == 401
    assert "Session has expired" in invalidated_res.json()["detail"] or "credentials" in invalidated_res.json()["detail"]

    # Login with new password
    new_login_res = client.post("/api/auth/login", data={"username": "admin", "password": temp_pass})
    assert new_login_res.status_code == 200
    new_token = new_login_res.json()["access_token"]
    new_headers = {"Authorization": f"Bearer {new_token}"}

    # Revert back to maintain consistency for other tests
    revert_res = client.post("/api/auth/change-password", headers=new_headers, json={"old_password": temp_pass, "new_password": ADMIN_PASSWORD})
    assert revert_res.status_code == 200

def test_departments_crud():
    login_res = client.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD})
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    get_res = client.get("/api/departments", headers=headers)
    assert get_res.status_code == 200
    depts = get_res.json()
    assert len(depts) >= 4

    dept_name = "DevOps & Cloud Engineering"
    create_res = client.post("/api/departments", headers=headers, json={"name": dept_name})
    assert create_res.status_code in [200, 201]
    created_dept = create_res.json()
    assert created_dept["name"] == dept_name
    dept_id = created_dept["id"]

    # Test modifying / renaming the created department
    rename_res = client.put(f"/api/departments/{dept_id}", headers=headers, json={"name": "DevOps & SRE"})
    assert rename_res.status_code == 200
    assert rename_res.json()["name"] == "DevOps & SRE"

    # Test modifying by name string and fallback POST
    rename_res2 = client.post("/api/departments/DevOps%20&%20SRE/update", headers=headers, json={"name": "DevOps & Platform Engineering"})
    assert rename_res2.status_code == 200
    assert rename_res2.json()["name"] == "DevOps & Platform Engineering"

    # Delete the created department
    delete_res = client.delete(f"/api/departments/{dept_id}", headers=headers)
    assert delete_res.status_code == 200
    assert delete_res.json()["id"] == dept_id

    # Test deleting by name and trailing slash with another test department
    c2 = client.post("/api/departments", headers=headers, json={"name": "Temporary Dept"})
    assert c2.status_code in [200, 201]
    del_name_res = client.delete("/api/departments/Temporary%20Dept/", headers=headers)
    assert del_name_res.status_code == 200

    # Test fallback POST delete endpoint
    c3 = client.post("/api/departments", headers=headers, json={"name": "Post Delete Dept"})
    assert c3.status_code in [200, 201]
    post_del_res = client.post("/api/departments/Post%20Delete%20Dept/delete", headers=headers)
    assert post_del_res.status_code == 200

    # Verify departments no longer exist
    get_res2 = client.get("/api/departments", headers=headers)
    remaining_names = [d["name"] for d in get_res2.json()]
    assert dept_name not in remaining_names
    assert "Temporary Dept" not in remaining_names
    assert "Post Delete Dept" not in remaining_names

def test_delete_department_with_assigned_employees_blocked():
    login_res = client.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD})
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    depts = client.get("/api/departments", headers=headers).json()
    eng_dept = next((d for d in depts if d["name"] == "Engineering"), None)
    if eng_dept:
        del_res = client.delete(f"/api/departments/{eng_dept['id']}", headers=headers)
        assert del_res.status_code == 400
        assert "cannot remove department" in del_res.json()["detail"].lower()

def test_employee_update():
    login_res = client.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD})
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    update_res = client.put(
        "/api/employees/EXP-101",
        headers=headers,
        json={"name": "Aarav Sharma Updated", "designation": "Staff Engineer"}
    )
    assert update_res.status_code == 200
    assert update_res.json()["name"] == "Aarav Sharma Updated"

    client.put(
        "/api/employees/EXP-101",
        headers=headers,
        json={"name": "Aarav Sharma", "designation": "Lead Full-Stack Engineer"}
    )

def test_manual_attendance_add_and_correct():
    login_res = client.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD})
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    add_res = client.post(
        "/api/attendance/records/manual-add",
        headers=headers,
        json={
            "employee_id": "EXP-101",
            "attendance_date": "2026-05-10",
            "attendance_classification": "PRESENT",
            "day_type": "FULL_DAY",
            "check_in_time": "10:15",
            "check_out_time": "19:15",
            "reason": "Card reader malfunction on May 10; manual addition"
        }
    )
    assert add_res.status_code == 200
    record = add_res.json()
    assert record["employee_id"] == "EXP-101"
    assert record["is_manually_corrected"] is True

def test_individual_employee_dashboard_back_month_history():
    login_res = client.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD})
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    today = date.today()
    curr_month_date = today.replace(day=2) if today.day == 1 else today.replace(day=1)

    res_back = client.post(
        "/api/attendance/records/manual-add",
        headers=headers,
        json={
            "employee_id": "EXP-101",
            "attendance_date": "2025-10-15",
            "attendance_classification": "PRESENT",
            "day_type": "FULL_DAY",
            "check_in_time": "10:00",
            "check_out_time": "18:30",
            "reason": "Seed past month record for dashboard test"
        }
    )
    assert res_back.status_code == 200

    res_curr = client.post(
        "/api/attendance/records/manual-add",
        headers=headers,
        json={
            "employee_id": "EXP-101",
            "attendance_date": curr_month_date.isoformat(),
            "attendance_classification": "PRESENT",
            "day_type": "FULL_DAY",
            "check_in_time": "10:00",
            "check_out_time": "18:00",
            "reason": "Seed current month record for dashboard isolation test"
        }
    )
    assert res_curr.status_code == 200

    dash_res = client.get(
        "/api/employees/EXP-101/dashboard?start_date=2025-10-01&end_date=2025-10-31",
        headers=headers
    )
    assert dash_res.status_code == 200
    data = dash_res.json()
    assert data["kpis"]["recorded_present_days"] == 1
    assert data["kpis"]["total_working_hours"] == 8.5

    history_dates = [r["date"] for r in data["attendance_history"]]
    assert "2025-10-15" in history_dates
    assert curr_month_date.isoformat() not in history_dates

    assert len(data["calendar"]) == 31
    assert data["calendar"][0]["date"] == "2025-10-01"

    bad_res = client.get(
        "/api/employees/EXP-101/dashboard?start_date=2025-10-31&end_date=2025-10-01",
        headers=headers
    )
    assert bad_res.status_code == 400


def test_auto_checkout_at_20_00_ist_for_unclosed_employee_only():
    from app.database import SessionLocal
    from app.models import AuditLog
    from app.services.attendance_service import AttendanceService

    db = SessionLocal()
    rec_ids = []
    try:
        # Clean up any leftover records on these test dates
        db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id.in_(["EXP-101", "EXP-104"]),
            AttendanceRecord.attendance_date.in_([date(2025, 11, 10), date(2025, 11, 12)])
        ).delete(synchronize_session=False)
        db.commit()

        # 1. Open check-in at 10:00 IST (04:30 UTC) on 2025-11-10 for EXP-101
        rec_open = AttendanceRecord(
            employee_id="EXP-101",
            attendance_date=date(2025, 11, 10),
            attendance_classification="PRESENT",
            day_type="FULL_DAY",
            check_in_timestamp=datetime(2025, 11, 10, 4, 30, tzinfo=timezone.utc),
            check_out_timestamp=None,
            recorded_working_duration=None,
            is_late=False,
            is_early_departure=False,
            is_incomplete=True,
        )
        # 2. Open check-in at 20:30 IST (15:00 UTC) on 2025-11-12 for EXP-101 (after 20:00 IST)
        rec_after_cutoff = AttendanceRecord(
            employee_id="EXP-101",
            attendance_date=date(2025, 11, 12),
            attendance_classification="PRESENT",
            day_type="FULL_DAY",
            check_in_timestamp=datetime(2025, 11, 12, 15, 0, tzinfo=timezone.utc),
            check_out_timestamp=None,
            recorded_working_duration=None,
            is_late=False,
            is_early_departure=False,
            is_incomplete=True,
        )
        db.add_all([rec_open, rec_after_cutoff])
        db.commit()
        db.refresh(rec_open)
        db.refresh(rec_after_cutoff)
        rec_ids = [rec_open.id, rec_after_cutoff.id]

        # Ensure EXP-104 has no record on 2025-11-10
        assert db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == "EXP-104",
            AttendanceRecord.attendance_date == date(2025, 11, 10)
        ).first() is None

        # 3. Sweep at 19:59 IST (14:29 UTC) on 2025-11-10 -> should NOT close yet
        early_updated = AttendanceService.auto_checkout_overdue_records(
            db, now_utc=datetime(2025, 11, 10, 14, 29, tzinfo=timezone.utc)
        )
        assert early_updated == []
        db.refresh(rec_open)
        assert rec_open.check_out_timestamp is None
        assert rec_open.is_incomplete is True

        # 4. Sweep at 20:00 IST (14:30 UTC) on 2025-11-10 -> should close EXP-101 only
        updated = AttendanceService.auto_checkout_overdue_records(
            db, now_utc=datetime(2025, 11, 10, 14, 30, tzinfo=timezone.utc)
        )
        assert len(updated) == 1
        assert updated[0].id == rec_open.id

        db.refresh(rec_open)
        cout = rec_open.check_out_timestamp
        if cout.tzinfo is None:
            cout = cout.replace(tzinfo=timezone.utc)
        assert cout == datetime(2025, 11, 10, 14, 30, tzinfo=timezone.utc)
        assert rec_open.recorded_working_duration == 10.0
        assert rec_open.is_incomplete is False

        # EXP-104 still has NO record on 2025-11-10
        assert db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == "EXP-104",
            AttendanceRecord.attendance_date == date(2025, 11, 10)
        ).first() is None

        # AuditLog created for SYSTEM AUTO_CHECK_OUT
        audit = db.query(AuditLog).filter(
            AuditLog.action == "AUTO_CHECK_OUT",
            AuditLog.actor == "SYSTEM",
            AuditLog.entity_id == str(rec_open.id)
        ).first()
        assert audit is not None

        # 5. Idempotency check at 20:05 IST -> returns empty
        again = AttendanceService.auto_checkout_overdue_records(
            db, now_utc=datetime(2025, 11, 10, 14, 35, tzinfo=timezone.utc)
        )
        assert again == []

        # 6. Sweep at 21:00 IST (15:30 UTC) on 2025-11-12 -> check-in after 20:00 IST NOT auto-closed
        after_updated = AttendanceService.auto_checkout_overdue_records(
            db, now_utc=datetime(2025, 11, 12, 15, 30, tzinfo=timezone.utc)
        )
        assert after_updated == []
        db.refresh(rec_after_cutoff)
        assert rec_after_cutoff.check_out_timestamp is None

        # 7. Exactly one AUTO_CHECK_OUT audit log exists for rec_open
        audit_count = db.query(AuditLog).filter(
            AuditLog.action == "AUTO_CHECK_OUT",
            AuditLog.entity_id == str(rec_open.id)
        ).count()
        assert audit_count == 1
    finally:
        if rec_ids:
            db.query(AuditLog).filter(
                AuditLog.action == "AUTO_CHECK_OUT",
                AuditLog.entity_id.in_([str(rid) for rid in rec_ids])
            ).delete(synchronize_session=False)
            db.query(AttendanceRecord).filter(
                AttendanceRecord.id.in_(rec_ids)
            ).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_auto_checkout_background_sweep_helper():
    from app.database import SessionLocal
    from app.main import _run_auto_checkout_sweep
    from app.models import AuditLog

    db = SessionLocal()
    rec_id = None
    try:
        db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == "EXP-101",
            AttendanceRecord.attendance_date == date(2025, 11, 11)
        ).delete(synchronize_session=False)
        db.commit()

        rec = AttendanceRecord(
            employee_id="EXP-101",
            attendance_date=date(2025, 11, 11),
            attendance_classification="PRESENT",
            day_type="FULL_DAY",
            check_in_timestamp=datetime(2025, 11, 11, 4, 30, tzinfo=timezone.utc),
            check_out_timestamp=None,
            recorded_working_duration=None,
            is_late=False,
            is_early_departure=False,
            is_incomplete=True,
        )
        db.add(rec)
        db.commit()
        db.refresh(rec)
        rec_id = rec.id
        db.close()

        events = _run_auto_checkout_sweep()
        matching = [e for e in events if e["employee_id"] == "EXP-101"]
        assert len(matching) >= 1
        assert matching[0]["auto_checkout"] is True
        assert matching[0]["duration"] == 10.0
    finally:
        cleanup_db = SessionLocal()
        if rec_id is not None:
            cleanup_db.query(AuditLog).filter(
                AuditLog.action == "AUTO_CHECK_OUT",
                AuditLog.entity_id == str(rec_id)
            ).delete(synchronize_session=False)
            cleanup_db.query(AttendanceRecord).filter(
                AttendanceRecord.id == rec_id
            ).delete(synchronize_session=False)
            cleanup_db.commit()
        cleanup_db.close()
