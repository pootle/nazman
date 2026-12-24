from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import Optional

from ..auth import get_current_user
from ..database import get_db
from ..services.pc_backup_service import PcBackupService
from ..wiring import get_pc_backup_service

router = APIRouter(
    prefix="/api/pc-backups",
    tags=["pc-backups"],
    dependencies=[Depends(get_current_user)],
)

# The heartbeat is posted by the generated client script, which has no admin
# session; it authenticates with the per-entry token baked into the script
# instead. An unknown or missing token is a 401.
heartbeat_router = APIRouter(prefix="/api/pc-backups", tags=["pc-backups"])


class PcBackupCreate(BaseModel):
    name: str
    username: str
    pc_label: str
    parent_dataset: str
    platform: str = "linux"
    snapshot_on_finish: bool = True
    retention: int = 72


class PcBackupUpdate(BaseModel):
    name: Optional[str] = None
    snapshot_on_finish: Optional[bool] = None
    retention: Optional[int] = None


class HeartbeatReport(BaseModel):
    token: str = ""
    status: str = "unknown"
    bytes: Optional[int] = None
    changed_bytes: Optional[int] = None
    error: Optional[str] = None


@router.get("")
async def list_entries(
    db: Session = Depends(get_db),
    service: PcBackupService = Depends(get_pc_backup_service),
):
    return [service.describe(db, entry) for entry in service.list_entries(db)]


@router.post("", status_code=201)
async def create_entry(
    body: PcBackupCreate,
    db: Session = Depends(get_db),
    service: PcBackupService = Depends(get_pc_backup_service),
):
    entry = await service.create_entry(
        db,
        name=body.name,
        username=body.username,
        pc_label=body.pc_label,
        parent_dataset=body.parent_dataset,
        platform=body.platform,
        snapshot_on_finish=body.snapshot_on_finish,
        retention=body.retention,
    )
    return service.describe(db, entry)


@router.get("/{entry_id}")
async def get_entry(
    entry_id: int,
    db: Session = Depends(get_db),
    service: PcBackupService = Depends(get_pc_backup_service),
):
    return service.describe(db, service.get_entry(db, entry_id))


@router.patch("/{entry_id}")
async def update_entry(
    entry_id: int,
    body: PcBackupUpdate,
    db: Session = Depends(get_db),
    service: PcBackupService = Depends(get_pc_backup_service),
):
    entry = await service.update_entry(
        db,
        entry_id,
        name=body.name,
        snapshot_on_finish=body.snapshot_on_finish,
        retention=body.retention,
    )
    return service.describe(db, entry)


@router.delete("/{entry_id}")
async def delete_entry(
    entry_id: int,
    destroy_dataset: bool = False,
    db: Session = Depends(get_db),
    service: PcBackupService = Depends(get_pc_backup_service),
):
    return await service.delete_entry(db, entry_id, destroy_dataset=destroy_dataset)


@router.get("/{entry_id}/script")
async def download_script(
    entry_id: int,
    request: Request,
    db: Session = Depends(get_db),
    service: PcBackupService = Depends(get_pc_backup_service),
):
    entry = service.get_entry(db, entry_id)
    nas_host = request.url.hostname or "nas"
    server_url = f"{request.url.scheme}://{request.url.netloc}"
    script = service.render_script(entry, nas_host=nas_host, server_url=server_url)
    # Windows downloads are always plain nazman-backup.ps1: a user keeps one
    # script per machine, so the name is unique within their file store.
    if entry.platform == "windows":
        filename = "nazman-backup.ps1"
    else:
        filename = f"nazman-backup-{entry.username}-{entry.pc_label}.sh"
    return PlainTextResponse(
        script,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


class RegisterKeyRequest(BaseModel):
    token: str = ""
    public_key: str = ""


@heartbeat_router.post("/register-key", response_class=PlainTextResponse)
async def register_key(
    body: RegisterKeyRequest,
    db: Session = Depends(get_db),
    service: PcBackupService = Depends(get_pc_backup_service),
):
    """Accept a Linux PC's SSH key; answers with this server's host keys."""
    entry = service.entry_by_token(db, body.token)
    if entry is None:
        raise HTTPException(status_code=401, detail="Invalid or missing backup token")
    return "\n".join(await service.register_key(db, entry, body.public_key)) + "\n"


@heartbeat_router.post("/heartbeat")
async def heartbeat(
    body: HeartbeatReport,
    db: Session = Depends(get_db),
    service: PcBackupService = Depends(get_pc_backup_service),
):
    entry = service.entry_by_token(db, body.token)
    if entry is None:
        raise HTTPException(status_code=401, detail="Invalid or missing backup token")
    await service.record_heartbeat(
        db,
        entry,
        status=body.status,
        bytes_transferred=body.bytes,
        changed_bytes=body.changed_bytes,
        error=body.error,
    )
    return {"ok": True}