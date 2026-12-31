import os
import uuid
import json
from datetime import datetime, date, timezone, timedelta
from typing import Optional, List, Tuple
from fastapi import UploadFile, HTTPException, status
from sqlalchemy.orm import Session

from app.config import settings
from app.services.object_storage import write_storage_object
from app.models import (
    LeaveRequest,
    AttendanceAttachment,
    AttendanceRecord,
    Employee,
    User,
    AuditLog,
    LeavePolicy,
    EmployeeLeaveBalance,
    LeaveBalanceTransaction,
    Notification,
)
from app.rbac import normalize_role
from app.services.attendance_service import get_company_tz, get_current_company_date_and_time

DEFAULT_LEAVE_POLICIES = {
    "CL": {
        "name": "Casual Leave",
        "annual_quota": 12.0,
        "carry_forward_limit": 0.0,
        "requires_document": False,
    },
    "MEDICAL": {
        "name": "Medical Leave",
        "annual_quota": 10.0,
        "carry_forward_limit": 0.0,
        "requires_document": True,
    },
}

ALLOWED_MIME_TYPES = {
    "application/pdf": [b"%PDF"],
    "image/png": [b"\x89PNG\r\n\x1a\n"],
    "image/jpeg": [b"\xff\xd8\xff"],
    "image/jpg": [b"\xff\xd8\xff"],
}

def validate_and_save_attachment(
    file: UploadFile,
    employee_id: str
) -> Tuple[str, str, str, str, int]:
    # Check size
    file.file.seek(0, os.SEEK_END)
    size = file.file.tell()
    file.file.seek(0)

    max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    if size > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Attachment size exceeds maximum limit of {settings.MAX_FILE_SIZE_MB}MB"
        )
    if size == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Attachment file cannot be empty"
        )

    # Magic byte inspection
    header = file.file.read(32)
    file.file.seek(0)

    matched = False
    detected_mime = None
    for mime, signatures in ALLOWED_MIME_TYPES.items():
        for sig in signatures:
            if header.startswith(sig):
                matched = True
                detected_mime = mime
                break
        if matched:
            break

    if not matched:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file format. Only PDF, JPG, and PNG documents are permitted."
        )

    # Generate secure random storage filename
    ext = os.path.splitext(file.filename or "")[1].lower()
    if not ext or ext not in [".pdf", ".jpg", ".jpeg", ".png"]:
        ext = ".pdf" if "pdf" in detected_mime else ".png"

    safe_emp = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in employee_id)
    safe_name = f"{safe_emp}_{uuid.uuid4().hex}{ext}"

    raw_bytes = file.file.read()
    if detected_mime == "application/pdf":
        for marker in (b"/JavaScript", b"/JS", b"/Launch", b"/OpenAction", b"/EmbeddedFile"):
            if marker in raw_bytes:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Uploaded PDF contains disallowed active content or embedded scripts."
                )

    object_key = f"hrms/attendance_attachments/{safe_emp}/{safe_name}"
    storage_ref = write_storage_object(raw_bytes, object_key, detected_mime)

    return file.filename, safe_name, storage_ref, detected_mime, size

class LeaveService:
    @staticmethod
    def create_leave_request(
        db: Session,
        employee: Employee,
        leave_type: str,
        start_date: date,
        end_date: date,
        reason: str,
        attachment_file: Optional[UploadFile] = None
    ) -> LeaveRequest:
        if end_date < start_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="End date cannot be prior to start date."
            )

        clean_leave_type = leave_type.upper().strip()
        if clean_leave_type not in ["CL", "MEDICAL"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid leave type. Only Casual Leave (CL) and Medical Leave (MEDICAL) are available."
            )

        has_file = bool(attachment_file and getattr(attachment_file, "filename", None) and str(attachment_file.filename).strip())

        if clean_leave_type == "MEDICAL" and not has_file:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Supporting document is mandatory for Medical Leave requests."
            )

        orig_name = None
        stored_name = None
        storage_ref = None
        mime_type = None
        file_size = 0

        # Save attachment safely if provided (mandatory for MEDICAL, optional for CL)
        if has_file:
            orig_name, stored_name, storage_ref, mime_type, file_size = validate_and_save_attachment(
                attachment_file, employee.employee_id
            )

        leave_req = LeaveRequest(
            employee_id=employee.employee_id,
            leave_type=clean_leave_type,
            start_date=start_date,
            end_date=end_date,
            reason=reason,
            status="PENDING"
        )
        db.add(leave_req)
        db.flush()

        if stored_name and storage_ref:
            attachment = AttendanceAttachment(
                leave_request_id=leave_req.id,
                employee_id=employee.employee_id,
                original_filename=orig_name,
                stored_filename=stored_name,
                mime_type=mime_type,
                file_size=file_size,
                storage_path=storage_ref
            )
            db.add(attachment)

        # Mark corresponding dates as pending absence if single day or span
        curr = start_date
        while curr <= end_date:
            existing_rec = db.query(AttendanceRecord).filter(
                AttendanceRecord.employee_id == employee.employee_id,
                AttendanceRecord.attendance_date == curr
            ).first()
            if not existing_rec:
                att_record = AttendanceRecord(
                    employee_id=employee.employee_id,
                    attendance_date=curr,
                    attendance_classification="ABSENT",
                    day_type="FULL_DAY",
                    is_incomplete=False,
                    related_leave_id=leave_req.id
                )
                db.add(att_record)
            curr += timedelta(days=1)

        db.add(
            Notification(
                recipient_role="ADMIN",
                event_type="LEAVE_REQUEST",
                title=f"New {clean_leave_type} Leave Request",
                message=f"{employee.name} ({employee.employee_id}) requested {clean_leave_type} leave from {start_date} to {end_date}.",
                related_entity_type="LEAVE_REQUEST",
                related_entity_id=str(leave_req.id),
            )
        )

        db.commit()
        db.refresh(leave_req)
        return leave_req

    @staticmethod
    def process_decision(
        db: Session,
        request_id: int,
        admin_user: User,
        status_choice: str,
        remarks: Optional[str] = None,
        rejection_reason: Optional[str] = None
    ) -> LeaveRequest:
        leave_req = db.query(LeaveRequest).filter(LeaveRequest.id == request_id).with_for_update().first()
        if not leave_req:
            raise HTTPException(status_code=404, detail="Leave request not found")

        if leave_req.status != "PENDING":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Leave request is already finalized as {leave_req.status}."
            )

        status_choice = status_choice.upper()
        if status_choice not in ["APPROVED", "REJECTED"]:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid decision status")

        # Governance rule: Manager and HR Admin leaves can ONLY be decided by Super Admin; no self-approval.
        reviewer_role = normalize_role(admin_user.role)
        requester_emp = db.query(Employee).filter(Employee.employee_id == leave_req.employee_id).first()
        requester_user = (
            db.query(User).filter(User.id == requester_emp.user_id).first()
            if (requester_emp and requester_emp.user_id)
            else None
        )
        requester_role = normalize_role(requester_user.role) if requester_user else "EMPLOYEE"

        if requester_role in ("MANAGER", "HR_ADMIN") and reviewer_role != "SUPER_ADMIN":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Leave requests from Managers and HR Admins can only be approved or rejected by a Super Admin.",
            )
        if requester_user and requester_user.id == admin_user.id and reviewer_role != "SUPER_ADMIN":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You cannot approve or reject your own leave request.",
            )

        now_utc = datetime.now(timezone.utc)
        leave_req.status = status_choice
        leave_req.reviewer_id = admin_user.id
        leave_req.review_timestamp = now_utc
        leave_req.decision_remarks = remarks
        leave_req.rejection_reason = rejection_reason if status_choice == "REJECTED" else None

        # Update affected attendance records
        if status_choice == "APPROVED":
            curr = leave_req.start_date
            while curr <= leave_req.end_date:
                rec = db.query(AttendanceRecord).filter(
                    AttendanceRecord.employee_id == leave_req.employee_id,
                    AttendanceRecord.attendance_date == curr
                ).first()
                if rec:
                    rec.attendance_classification = "ON_LEAVE"
                    rec.day_type = "FULL_DAY"
                    rec.check_in_timestamp = None
                    rec.check_out_timestamp = None
                    rec.recorded_working_duration = 0.0
                    rec.is_late = False
                    rec.is_early_departure = False
                    rec.is_incomplete = False
                    rec.related_leave_id = leave_req.id
                else:
                    new_rec = AttendanceRecord(
                        employee_id=leave_req.employee_id,
                        attendance_date=curr,
                        attendance_classification="ON_LEAVE",
                        day_type="FULL_DAY",
                        check_in_timestamp=None,
                        check_out_timestamp=None,
                        recorded_working_duration=0.0,
                        is_late=False,
                        is_early_departure=False,
                        is_incomplete=False,
                        related_leave_id=leave_req.id
                    )
                    db.add(new_rec)
                curr += timedelta(days=1)

            # Idempotent leave-balance ledger deduction
            leave_days = float((leave_req.end_date - leave_req.start_date).days + 1)
            leave_year = leave_req.start_date.year
            balance = LeaveService.ensure_employee_balance(
                db, leave_req.employee_id, leave_req.leave_type, leave_year, admin_user.id
            )
            existing_tx = (
                db.query(LeaveBalanceTransaction)
                .filter(
                    LeaveBalanceTransaction.related_leave_request_id == leave_req.id,
                    LeaveBalanceTransaction.transaction_type == "APPROVED_LEAVE",
                )
                .first()
            )
            if not existing_tx:
                db.add(
                    LeaveBalanceTransaction(
                        employee_id=leave_req.employee_id,
                        leave_type=leave_req.leave_type,
                        year=leave_year,
                        transaction_type="APPROVED_LEAVE",
                        days_delta=-leave_days,
                        related_leave_request_id=leave_req.id,
                        remarks=f"Approved {leave_req.leave_type} leave ({leave_req.start_date} to {leave_req.end_date})",
                        created_by_user_id=admin_user.id,
                    )
                )
                balance.used_days = round(balance.used_days + leave_days, 2)
        elif status_choice == "REJECTED":
            # If rejected, remove any pending absence placeholder so everything remains as it is
            curr = leave_req.start_date
            while curr <= leave_req.end_date:
                rec = db.query(AttendanceRecord).filter(
                    AttendanceRecord.employee_id == leave_req.employee_id,
                    AttendanceRecord.attendance_date == curr,
                    AttendanceRecord.related_leave_id == leave_req.id
                ).first()
                if rec:
                    if rec.check_in_timestamp is None:
                        db.delete(rec)
                    else:
                        rec.related_leave_id = None
                curr += timedelta(days=1)

        # Audit log
        audit = AuditLog(
            actor=admin_user.username,
            actor_role="ADMIN",
            action=f"LEAVE_{status_choice}",
            entity_type="LEAVE_REQUEST",
            entity_id=str(leave_req.id),
            before_values=json.dumps({"status": "PENDING"}),
            after_values=json.dumps({"status": status_choice, "remarks": remarks, "rejection": rejection_reason}),
            reason=remarks or rejection_reason or "Leave review decision"
        )
        db.add(audit)
        db.add(
            Notification(
                recipient_role="EMPLOYEE",
                recipient_id=leave_req.employee_id,
                event_type="LEAVE_DECISION",
                title=f"Leave Request {status_choice.title()}",
                message=f"Your {leave_req.leave_type} leave ({leave_req.start_date} to {leave_req.end_date}) was {status_choice.lower()}.",
                related_entity_type="LEAVE_REQUEST",
                related_entity_id=str(leave_req.id),
            )
        )

        db.commit()
        db.refresh(leave_req)
        return leave_req

    @staticmethod
    def ensure_default_policies(db: Session) -> List[LeavePolicy]:
        policies = []
        created = False
        for code, cfg in DEFAULT_LEAVE_POLICIES.items():
            pol = db.query(LeavePolicy).filter(LeavePolicy.leave_type == code).first()
            if not pol:
                pol = LeavePolicy(
                    leave_type=code,
                    name=cfg["name"],
                    annual_quota=cfg["annual_quota"],
                    carry_forward_limit=cfg["carry_forward_limit"],
                    requires_document=cfg["requires_document"],
                    is_active=True,
                )
                db.add(pol)
                created = True
            policies.append(pol)
        if created:
            db.flush()
        return policies

    @staticmethod
    def ensure_employee_balance(
        db: Session,
        employee_id: str,
        leave_type: str,
        year: int,
        actor_user_id: Optional[int] = None,
    ) -> EmployeeLeaveBalance:
        LeaveService.ensure_default_policies(db)
        bal = (
            db.query(EmployeeLeaveBalance)
            .filter(
                EmployeeLeaveBalance.employee_id == employee_id,
                EmployeeLeaveBalance.leave_type == leave_type,
                EmployeeLeaveBalance.year == year,
            )
            .first()
        )
        if not bal:
            pol = db.query(LeavePolicy).filter(LeavePolicy.leave_type == leave_type).first()
            quota = pol.annual_quota if pol else DEFAULT_LEAVE_POLICIES.get(leave_type, {}).get("annual_quota", 0.0)
            bal = EmployeeLeaveBalance(
                employee_id=employee_id,
                leave_type=leave_type,
                year=year,
                opening_balance=quota,
                accrued_days=0.0,
                used_days=0.0,
                adjusted_days=0.0,
            )
            db.add(bal)
            db.flush()
            db.add(
                LeaveBalanceTransaction(
                    employee_id=employee_id,
                    leave_type=leave_type,
                    year=year,
                    transaction_type="OPENING",
                    days_delta=quota,
                    remarks=f"Annual opening quota for {year}",
                    created_by_user_id=actor_user_id,
                )
            )
            db.flush()
        return bal

    @staticmethod
    def get_employee_balances(db: Session, employee_id: str, year: Optional[int] = None) -> dict:
        curr_date, _ = get_current_company_date_and_time()
        target_year = year or curr_date.year
        policies = {p.leave_type: p for p in LeaveService.ensure_default_policies(db)}
        balances_out = []
        for code in ["CL", "MEDICAL"]:
            bal = LeaveService.ensure_employee_balance(db, employee_id, code, target_year)
            pol = policies.get(code)
            available = round(bal.opening_balance + bal.accrued_days + bal.adjusted_days - bal.used_days, 2)
            balances_out.append({
                "leave_type": code,
                "name": pol.name if pol else code,
                "year": target_year,
                "annual_quota": pol.annual_quota if pol else bal.opening_balance,
                "opening_balance": bal.opening_balance,
                "accrued_days": bal.accrued_days,
                "used_days": bal.used_days,
                "adjusted_days": bal.adjusted_days,
                "available_days": available,
                "requires_document": pol.requires_document if pol else (code == "MEDICAL"),
            })
        db.commit()

        txs = (
            db.query(LeaveBalanceTransaction)
            .filter(
                LeaveBalanceTransaction.employee_id == employee_id,
                LeaveBalanceTransaction.year == target_year,
            )
            .order_by(LeaveBalanceTransaction.created_at.desc(), LeaveBalanceTransaction.id.desc())
            .limit(50)
            .all()
        )
        return {
            "employee_id": employee_id,
            "year": target_year,
            "balances": balances_out,
            "transactions": [
                {
                    "id": t.id,
                    "leave_type": t.leave_type,
                    "transaction_type": t.transaction_type,
                    "days_delta": t.days_delta,
                    "related_leave_request_id": t.related_leave_request_id,
                    "remarks": t.remarks,
                    "created_at": t.created_at.isoformat() if t.created_at else None,
                }
                for t in txs
            ],
        }

    @staticmethod
    def adjust_employee_balance(
        db: Session,
        employee_id: str,
        leave_type: str,
        year: int,
        days_delta: float,
        remarks: str,
        admin_user: User,
    ) -> dict:
        clean_type = leave_type.upper().strip()
        if clean_type not in ["CL", "MEDICAL"]:
            raise HTTPException(status_code=400, detail="Only CL and MEDICAL leave types are supported.")
        if days_delta == 0:
            raise HTTPException(status_code=400, detail="days_delta cannot be zero.")
        emp = db.query(Employee).filter(Employee.employee_id == employee_id).first()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found.")

        bal = LeaveService.ensure_employee_balance(db, employee_id, clean_type, year, admin_user.id)
        before_adj = bal.adjusted_days
        bal.adjusted_days = round(bal.adjusted_days + days_delta, 2)
        db.add(
            LeaveBalanceTransaction(
                employee_id=employee_id,
                leave_type=clean_type,
                year=year,
                transaction_type="ADJUSTMENT",
                days_delta=days_delta,
                remarks=remarks.strip() or "HR manual balance adjustment",
                created_by_user_id=admin_user.id,
            )
        )
        db.add(
            AuditLog(
                actor=admin_user.username,
                actor_role=admin_user.role,
                action="LEAVE_BALANCE_ADJUSTED",
                entity_type="LEAVE_BALANCE",
                entity_id=f"{employee_id}:{clean_type}:{year}",
                before_values=json.dumps({"adjusted_days": before_adj}),
                after_values=json.dumps({"adjusted_days": bal.adjusted_days, "days_delta": days_delta}),
                reason=remarks.strip() or "HR manual balance adjustment",
            )
        )
        db.commit()
        available = round(bal.opening_balance + bal.accrued_days + bal.adjusted_days - bal.used_days, 2)
        return {
            "employee_id": employee_id,
            "leave_type": clean_type,
            "year": year,
            "opening_balance": bal.opening_balance,
            "accrued_days": bal.accrued_days,
            "used_days": bal.used_days,
            "adjusted_days": bal.adjusted_days,
            "available_days": available,
        }

    @staticmethod
    def cancel_leave_request(
        db: Session,
        request_id: int,
        actor_user: User,
        reason: Optional[str] = None,
        restrict_employee_id: Optional[str] = None,
    ) -> LeaveRequest:
        leave_req = db.query(LeaveRequest).filter(LeaveRequest.id == request_id).with_for_update().first()
        if not leave_req:
            raise HTTPException(status_code=404, detail="Leave request not found")
        if restrict_employee_id and leave_req.employee_id != restrict_employee_id:
            raise HTTPException(status_code=404, detail="Leave request not found")

        if leave_req.status not in ["PENDING", "APPROVED"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot cancel a leave request in status {leave_req.status}.",
            )

        if restrict_employee_id and leave_req.status == "APPROVED":
            curr_date, _ = get_current_company_date_and_time()
            if leave_req.end_date < curr_date:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Past approved leave requests cannot be self-cancelled. Please contact HR.",
                )

        prev_status = leave_req.status
        leave_req.status = "CANCELLED"
        leave_req.decision_remarks = (reason or "").strip() or f"Cancelled by {actor_user.username}"

        # Clean up attendance placeholders or ON_LEAVE rows created by this leave request
        curr = leave_req.start_date
        while curr <= leave_req.end_date:
            rec = (
                db.query(AttendanceRecord)
                .filter(
                    AttendanceRecord.employee_id == leave_req.employee_id,
                    AttendanceRecord.attendance_date == curr,
                    AttendanceRecord.related_leave_id == leave_req.id,
                )
                .first()
            )
            if rec:
                if rec.check_in_timestamp is None:
                    db.delete(rec)
                else:
                    rec.related_leave_id = None
            curr += timedelta(days=1)

        # Idempotent refund if leave was previously APPROVED and deducted
        if prev_status == "APPROVED":
            approved_tx = (
                db.query(LeaveBalanceTransaction)
                .filter(
                    LeaveBalanceTransaction.related_leave_request_id == leave_req.id,
                    LeaveBalanceTransaction.transaction_type == "APPROVED_LEAVE",
                )
                .first()
            )
            existing_refund = (
                db.query(LeaveBalanceTransaction)
                .filter(
                    LeaveBalanceTransaction.related_leave_request_id == leave_req.id,
                    LeaveBalanceTransaction.transaction_type == "CANCELLATION_REFUND",
                )
                .first()
            )
            if approved_tx and not existing_refund:
                refund_days = abs(approved_tx.days_delta)
                leave_year = leave_req.start_date.year
                balance = LeaveService.ensure_employee_balance(
                    db, leave_req.employee_id, leave_req.leave_type, leave_year, actor_user.id
                )
                db.add(
                    LeaveBalanceTransaction(
                        employee_id=leave_req.employee_id,
                        leave_type=leave_req.leave_type,
                        year=leave_year,
                        transaction_type="CANCELLATION_REFUND",
                        days_delta=refund_days,
                        related_leave_request_id=leave_req.id,
                        remarks=leave_req.decision_remarks,
                        created_by_user_id=actor_user.id,
                    )
                )
                balance.used_days = max(0.0, round(balance.used_days - refund_days, 2))

        db.add(
            AuditLog(
                actor=actor_user.username,
                actor_role=actor_user.role,
                action="LEAVE_CANCELLED",
                entity_type="LEAVE_REQUEST",
                entity_id=str(leave_req.id),
                before_values=json.dumps({"status": prev_status}),
                after_values=json.dumps({"status": "CANCELLED", "remarks": leave_req.decision_remarks}),
                reason=leave_req.decision_remarks,
            )
        )
        db.commit()
        db.refresh(leave_req)
        return leave_req
