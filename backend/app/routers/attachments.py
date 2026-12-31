import os
import re
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AttendanceAttachment, User
from app.rbac import require_any_permission
from app.config import settings
from app.services.object_storage import read_storage_ref

router = APIRouter(prefix="/api/attachments", tags=["Attachments"])

@router.get("/{attachment_id}/download")
def download_attachment(
    attachment_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_any_permission("leave.approve", "audit.read")),
):
    attachment = db.query(AttendanceAttachment).filter(AttendanceAttachment.id == attachment_id).first()
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment record not found")

    try:
        content = read_storage_ref(attachment.storage_path, allowed_local_root=settings.STORAGE_DIR)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Physical document not found on server") from exc

    # Sanitize download filename for Content-Disposition header against CR/LF and quotes
    safe_filename = re.sub(r'[\r\n"]', '_', attachment.original_filename or f"attachment_{attachment_id}")

    return Response(
        content=content,
        media_type=attachment.mime_type or "application/octet-stream",
        headers={"Content-Disposition": f'inline; filename="{safe_filename}"'},
    )
