from datetime import datetime, date, time, timezone, timedelta
from typing import Optional, Tuple, Dict, Any, List
from zoneinfo import ZoneInfo
from sqlalchemy.orm import Session, joinedload
from fastapi import HTTPException, status
import json

from app.config import settings
from app.models import AttendanceRecord, Employee, WorkSchedule, AuditLog, Notification, LeaveRequest
from app.services.event_service import broadcaster

def get_company_tz():
    try:
        return ZoneInfo(settings.COMPANY_TIMEZONE)
    except Exception:
        try:
            return ZoneInfo("Asia/Kolkata")
        except Exception:
            return timezone(timedelta(hours=5, minutes=30))

AUTO_CHECKOUT_TIME = time(20, 0)

def get_current_company_date_and_time() -> Tuple[date, datetime]:
    tz = get_company_tz()
    local_now = datetime.now(tz)
    return local_now.date(), datetime.now(timezone.utc)

def calculate_working_hours(check_in: datetime, check_out: datetime) -> float:
    if not check_in or not check_out:
        return 0.0
    if check_in.tzinfo is None and check_out.tzinfo is not None:
        check_in = check_in.replace(tzinfo=check_out.tzinfo)
    elif check_out.tzinfo is None and check_in.tzinfo is not None:
        check_out = check_out.replace(tzinfo=check_in.tzinfo)
    if check_out <= check_in:
        return 0.0
    diff = check_out - check_in
    return round(diff.total_seconds() / 3600.0, 2)

def check_lateness(check_in_local: datetime, schedule: Optional[WorkSchedule]) -> bool:
    if not schedule or not schedule.start_time:
        return False
    try:
        sched_h, sched_m = map(int, schedule.start_time.split(":")[:2])
        sched_time = time(sched_h, sched_m)
        sched_dt = datetime.combine(check_in_local.date(), sched_time, tzinfo=check_in_local.tzinfo)
        grace_limit = sched_dt + timedelta(minutes=schedule.late_arrival_threshold_minutes)
        return check_in_local > grace_limit
    except Exception:
        return False

def check_early_departure(check_out_local: datetime, schedule: Optional[WorkSchedule]) -> bool:
    if not schedule or not schedule.end_time:
        return False
    try:
        sched_h, sched_m = map(int, schedule.end_time.split(":")[:2])
        sched_time = time(sched_h, sched_m)
        sched_dt = datetime.combine(check_out_local.date(), sched_time, tzinfo=check_out_local.tzinfo)
        return check_out_local < sched_dt
    except Exception:
        return False

class AttendanceService:
    @staticmethod
    def process_check_in(
        db: Session, 
        employee: Employee, 
        day_type: str = "FULL_DAY"
    ) -> AttendanceRecord:
        AttendanceService.auto_checkout_overdue_records(db, employee_id=employee.employee_id)
        current_date, now_utc = get_current_company_date_and_time()
        tz = get_company_tz()
        local_now = datetime.now(tz)

        # Check if employee has an approved leave for today
        approved_leave = db.query(LeaveRequest).filter(
            LeaveRequest.employee_id == employee.employee_id,
            LeaveRequest.status == "APPROVED",
            LeaveRequest.start_date <= current_date,
            LeaveRequest.end_date >= current_date
        ).first()
        if approved_leave:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Your leave request has been approved for today. Check-in is not required."
            )

        # Check if record already exists for today
        existing = db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == employee.employee_id,
            AttendanceRecord.attendance_date == current_date
        ).with_for_update().first()

        if existing:
            # If already marked on leave or absent
            if existing.attendance_classification == "ON_LEAVE":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Your leave request has been approved for today. Check-in is not required."
                )
            if existing.attendance_classification == "ABSENT":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Attendance already marked as ABSENT for today. Administrative review required."
                )
            if existing.check_in_timestamp:
                # Idempotent response: return existing record
                return existing

        schedule = employee.schedule
        is_late = check_lateness(local_now, schedule)

        if not existing:
            classification = "PRESENT" if day_type == "FULL_DAY" else "HALF_DAY"
            record = AttendanceRecord(
                employee_id=employee.employee_id,
                attendance_date=current_date,
                attendance_classification=classification,
                day_type=day_type,
                check_in_timestamp=now_utc,
                check_out_timestamp=None,
                recorded_working_duration=None,
                is_late=is_late,
                is_early_departure=False,
                is_incomplete=True,
                schedule_id=schedule.id if schedule else None
            )
            db.add(record)
            db.commit()
            db.refresh(record)
            return record
        else:
            existing.check_in_timestamp = now_utc
            existing.is_late = is_late
            existing.is_incomplete = True
            existing.day_type = day_type
            db.commit()
            db.refresh(existing)
            return existing

    @staticmethod
    def auto_checkout_overdue_records(
        db: Session,
        now_utc: Optional[datetime] = None,
        employee_id: Optional[str] = None,
    ) -> List[AttendanceRecord]:
        """Automatically check out open check-in records at 20:00 IST for employees who forgot to check out."""
        tz = get_company_tz()
        current_utc = now_utc or datetime.now(timezone.utc)
        if current_utc.tzinfo is None:
            current_utc = current_utc.replace(tzinfo=timezone.utc)
        local_now = current_utc.astimezone(tz)
        curr_date = local_now.date()
        max_date = curr_date if local_now.time() >= AUTO_CHECKOUT_TIME else (curr_date - timedelta(days=1))

        query = db.query(AttendanceRecord).options(
            joinedload(AttendanceRecord.employee).joinedload(Employee.schedule)
        ).filter(
            AttendanceRecord.check_in_timestamp.isnot(None),
            AttendanceRecord.check_out_timestamp.is_(None),
            AttendanceRecord.attendance_date <= max_date,
            AttendanceRecord.attendance_classification.notin_(["ABSENT", "ON_LEAVE"]),
        )
        if employee_id:
            query = query.filter(AttendanceRecord.employee_id == employee_id)

        open_records = query.with_for_update(skip_locked=True).all()
        if not open_records:
            return []

        updated: List[AttendanceRecord] = []
        for record in open_records:
            cutoff_local = datetime.combine(record.attendance_date, AUTO_CHECKOUT_TIME, tzinfo=tz)
            cutoff_utc = cutoff_local.astimezone(timezone.utc)
            check_in_ts = record.check_in_timestamp
            if check_in_ts.tzinfo is None:
                check_in_ts = check_in_ts.replace(tzinfo=timezone.utc)
            if check_in_ts >= cutoff_utc:
                continue

            record.check_out_timestamp = cutoff_utc
            record.recorded_working_duration = calculate_working_hours(check_in_ts, cutoff_utc)
            schedule = record.employee.schedule if record.employee else None
            record.is_early_departure = check_early_departure(cutoff_local, schedule)
            record.is_incomplete = False

            db.add(AuditLog(
                actor="SYSTEM",
                actor_role="SYSTEM",
                action="AUTO_CHECK_OUT",
                entity_type="ATTENDANCE",
                entity_id=str(record.id),
                after_values=json.dumps({
                    "employee_id": record.employee_id,
                    "attendance_date": record.attendance_date.isoformat(),
                    "check_out_timestamp": cutoff_utc.isoformat(),
                    "recorded_working_duration": record.recorded_working_duration,
                }),
                reason="Automatic check-out at 20:00 IST for unclosed check-in",
            ))
            updated.append(record)

        if updated:
            try:
                db.commit()
            except Exception:
                db.rollback()
                raise
        return updated

    @staticmethod
    def process_check_out(db: Session, employee: Employee) -> AttendanceRecord:
        AttendanceService.auto_checkout_overdue_records(db, employee_id=employee.employee_id)
        current_date, now_utc = get_current_company_date_and_time()
        tz = get_company_tz()
        local_now = datetime.now(tz)

        record = db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == employee.employee_id,
            AttendanceRecord.attendance_date == current_date
        ).with_for_update().first()

        approved_leave = db.query(LeaveRequest).filter(
            LeaveRequest.employee_id == employee.employee_id,
            LeaveRequest.status == "APPROVED",
            LeaveRequest.start_date <= current_date,
            LeaveRequest.end_date >= current_date
        ).first()
        if approved_leave:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Your leave request has been approved for today. Check-out is not required."
            )

        if not record:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No check-in record found for today. Check-in is required before checking out."
            )

        if record.attendance_classification == "ON_LEAVE":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Your leave request has been approved for today. Check-out is not required."
            )
        if record.attendance_classification == "ABSENT":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot check out on an absent record."
            )

        if not record.check_in_timestamp:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Check-in timestamp is missing. Please contact your administrator."
            )

        # Idempotency: If already checked out, do not overwrite timestamp!
        if record.check_out_timestamp is not None:
            return record

        # Perform checkout
        record.check_out_timestamp = now_utc
        duration = calculate_working_hours(record.check_in_timestamp, now_utc)
        record.recorded_working_duration = duration
        record.is_early_departure = check_early_departure(local_now, employee.schedule)
        record.is_incomplete = False

        db.commit()
        db.refresh(record)
        return record

    @staticmethod
    def add_manual_attendance(
        db: Session,
        employee_id: str,
        attendance_date: date,
        classification: str,
        day_type: str,
        check_in_time: Optional[str],
        check_out_time: Optional[str],
        reason: str,
        admin_actor: str,
        user_id: int
    ) -> AttendanceRecord:
        emp = db.query(Employee).filter(Employee.employee_id == employee_id).first()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found")

        tz = get_company_tz()
        check_in_dt = None
        check_out_dt = None

        if check_in_time and ":" in check_in_time:
            h, m = map(int, check_in_time.split(":")[:2])
            check_in_dt = datetime(attendance_date.year, attendance_date.month, attendance_date.day, h, m, tzinfo=tz)

        if check_out_time and ":" in check_out_time:
            h, m = map(int, check_out_time.split(":")[:2])
            check_out_dt = datetime(attendance_date.year, attendance_date.month, attendance_date.day, h, m, tzinfo=tz)

        record = db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.attendance_date == attendance_date
        ).first()

        duration = 0.0
        if check_in_dt and check_out_dt:
            duration = calculate_working_hours(check_in_dt, check_out_dt)

        is_late = check_lateness(check_in_dt, emp.schedule) if check_in_dt else False

        if record:
            record.attendance_classification = classification
            record.day_type = day_type
            if check_in_dt:
                record.check_in_timestamp = check_in_dt
            if check_out_dt:
                record.check_out_timestamp = check_out_dt
            if check_in_dt and check_out_dt:
                record.recorded_working_duration = duration
            record.is_late = is_late
            record.is_incomplete = bool(record.check_in_timestamp and not record.check_out_timestamp)
            record.is_manually_corrected = True
            record.correction_reason = reason
            record.corrected_by_user_id = user_id
        else:
            record = AttendanceRecord(
                employee_id=employee_id,
                attendance_date=attendance_date,
                attendance_classification=classification,
                day_type=day_type,
                check_in_timestamp=check_in_dt,
                check_out_timestamp=check_out_dt,
                recorded_working_duration=duration,
                is_late=is_late,
                is_incomplete=bool(check_in_dt and not check_out_dt),
                is_manually_corrected=True,
                correction_reason=reason,
                corrected_by_user_id=user_id
            )
            db.add(record)

        audit = AuditLog(
            actor=admin_actor,
            actor_role="ADMIN",
            action="MANUAL_ATTENDANCE_ENTRY",
            entity_type="ATTENDANCE_RECORD",
            entity_id=f"{employee_id}_{attendance_date}",
            after_values=json.dumps({
                "employee_id": employee_id,
                "date": attendance_date.isoformat(),
                "status": classification,
                "duration": duration
            }),
            reason=reason
        )
        db.add(audit)
        db.commit()
        db.refresh(record)
        return record

    @staticmethod
    def get_today_status(db: Session, employee_id: str) -> Optional[AttendanceRecord]:
        current_date, _ = get_current_company_date_and_time()
        return db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.attendance_date == current_date
        ).first()

    @staticmethod
    def manual_correction(
        db: Session,
        record_id: int,
        admin_actor: str,
        user_id: int,
        classification: Optional[str],
        day_type: Optional[str],
        check_in: Optional[datetime],
        check_out: Optional[datetime],
        reason: str,
        ip: Optional[str] = None
    ) -> AttendanceRecord:
        record = db.query(AttendanceRecord).filter(AttendanceRecord.id == record_id).with_for_update().first()
        if not record:
            raise HTTPException(status_code=404, detail="Attendance record not found")

        before_state = {
            "classification": record.attendance_classification,
            "day_type": record.day_type,
            "check_in": record.check_in_timestamp.isoformat() if record.check_in_timestamp else None,
            "check_out": record.check_out_timestamp.isoformat() if record.check_out_timestamp else None,
            "duration": record.recorded_working_duration,
        }

        if classification:
            record.attendance_classification = classification
        if day_type:
            record.day_type = day_type
        if check_in is not None:
            record.check_in_timestamp = check_in
        if check_out is not None:
            record.check_out_timestamp = check_out

        if record.check_in_timestamp and record.check_out_timestamp:
            record.recorded_working_duration = calculate_working_hours(
                record.check_in_timestamp, record.check_out_timestamp
            )
            record.is_incomplete = False
        else:
            record.is_incomplete = bool(record.check_in_timestamp and not record.check_out_timestamp)

        record.is_manually_corrected = True
        record.correction_reason = reason
        record.corrected_by_user_id = user_id

        after_state = {
            "classification": record.attendance_classification,
            "day_type": record.day_type,
            "check_in": record.check_in_timestamp.isoformat() if record.check_in_timestamp else None,
            "check_out": record.check_out_timestamp.isoformat() if record.check_out_timestamp else None,
            "duration": record.recorded_working_duration,
        }

        # Log audit trail
        audit = AuditLog(
            actor=admin_actor,
            actor_role="ADMIN",
            action="ATTENDANCE_CORRECTION",
            entity_type="ATTENDANCE_RECORD",
            entity_id=str(record.id),
            before_values=json.dumps(before_state),
            after_values=json.dumps(after_state),
            reason=reason,
            ip_address=ip
        )
        db.add(audit)
        db.commit()
        db.refresh(record)
        return record

    @staticmethod
    def add_manual_attendance(
        db: Session,
        employee_id: str,
        attendance_date: date,
        classification: str,
        day_type: str,
        check_in_time: Optional[str],
        check_out_time: Optional[str],
        reason: str,
        admin_actor: str,
        user_id: int
    ) -> AttendanceRecord:
        emp = db.query(Employee).filter(Employee.employee_id == employee_id).first()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found")

        tz = get_company_tz()
        check_in_dt = None
        check_out_dt = None

        if check_in_time and ":" in check_in_time:
            h, m = map(int, check_in_time.split(":")[:2])
            check_in_dt = datetime(attendance_date.year, attendance_date.month, attendance_date.day, h, m, tzinfo=tz)

        if check_out_time and ":" in check_out_time:
            h, m = map(int, check_out_time.split(":")[:2])
            check_out_dt = datetime(attendance_date.year, attendance_date.month, attendance_date.day, h, m, tzinfo=tz)

        record = db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.attendance_date == attendance_date
        ).first()

        duration = 0.0
        if check_in_dt and check_out_dt:
            duration = calculate_working_hours(check_in_dt, check_out_dt)

        is_late = check_lateness(check_in_dt, emp.schedule) if check_in_dt else False

        if record:
            record.attendance_classification = classification
            record.day_type = day_type
            if check_in_dt:
                record.check_in_timestamp = check_in_dt
            if check_out_dt:
                record.check_out_timestamp = check_out_dt
            if check_in_dt and check_out_dt:
                record.recorded_working_duration = duration
            record.is_late = is_late
            record.is_incomplete = bool(record.check_in_timestamp and not record.check_out_timestamp)
            record.is_manually_corrected = True
            record.correction_reason = reason
            record.corrected_by_user_id = user_id
        else:
            record = AttendanceRecord(
                employee_id=employee_id,
                attendance_date=attendance_date,
                attendance_classification=classification,
                day_type=day_type,
                check_in_timestamp=check_in_dt,
                check_out_timestamp=check_out_dt,
                recorded_working_duration=duration,
                is_late=is_late,
                is_incomplete=bool(check_in_dt and not check_out_dt),
                is_manually_corrected=True,
                correction_reason=reason,
                corrected_by_user_id=user_id
            )
            db.add(record)

        audit = AuditLog(
            actor=admin_actor,
            actor_role="ADMIN",
            action="MANUAL_ATTENDANCE_ENTRY",
            entity_type="ATTENDANCE_RECORD",
            entity_id=f"{employee_id}_{attendance_date}",
            after_values=json.dumps({
                "employee_id": employee_id,
                "date": attendance_date.isoformat(),
                "status": classification,
                "duration": duration
            }),
            reason=reason
        )
        db.add(audit)
        db.commit()
        db.refresh(record)
        return record
