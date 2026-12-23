from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse, JSONResponse
from pathlib import Path

from .config import get_settings, ensure_directories
from .database import get_db_context, init_db
from .utils.exceptions import NAZManError, NotFoundError
from .utils.guide import guide_page_context, load_guide_md, render_guide_md
from .wiring import get_container
from .api import (
    disks_router, pools_router, datasets_router,
    backup_groups_router, pc_backups_router, pc_backup_heartbeat_router,
    nfs_router, smb_router, snapshots_router,
    backup_router, zfs_backup_router,
    system_restore_router,
    system_router, health_router, metrics_router, auth_router, alerts_router,
    notifications_router, tasks_router,
)

# Get application settings
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()

    container = get_container()

    # Initialise the persistent metrics store and load per-pool logging flags.
    container.metrics_store.connect()

    # Fail sessions/runs a previous process left 'running' (crash/reboot) and
    # destroy their orphaned snapshots before the scheduler can start new work.
    with get_db_context() as db:
        await container.backup_groups.recover_orphaned_backups(db)

    # Start the scheduler (loads persisted tasks) and the metrics recorder.
    await container.scheduler.start()
    # Reconcile backup group crons into scheduler jobs, so a group configured
    # in the UI survives a restart (and a job whose group is gone is removed).
    with get_db_context() as db:
        await container.backup_groups.sync_scheduled_tasks(db)
    await container.metrics.start()

    # Start the alert poller (no-op while alerting is disabled).
    await container.alerts.start()

    # Start the disk watcher (backup-disk transitions + idle spin-down).
    await container.watch.start()

    # Feed the front LEDs (no-op on other hardware).
    await container.panel.start()

    # Initialise + prune the persistent command log store.
    from .utils.command_log_store import command_log_store
    command_log_store.connect()
    command_log_store.prune()

    # Initialise + prune the notification journal.
    from .utils.notification_store import notification_store
    notification_store.connect()
    notification_store.prune()

    yield

    await container.scheduler.stop()
    await container.metrics.stop()
    await container.alerts.stop()
    await container.watch.stop()
    await container.panel.stop()
    container.metrics_store.close()

    from .utils.command_log_store import command_log_store
    command_log_store.close()

    from .utils.notification_store import notification_store
    notification_store.close()

    # Ephemeral kernel-name knowledge does not survive restarts.
    from .utils.devices import clear_device_map
    clear_device_map()


# Create FastAPI app
app = FastAPI(
    title=settings.app_title,
    version=settings.app_version,
    description="Web-based ZFS NAS management for Ubuntu Server",
    lifespan=lifespan,
)

# Ensure required directories exist
ensure_directories()


@app.exception_handler(NotFoundError)
async def not_found_error_handler(request: Request, exc: NotFoundError):
    """Domain 'entity does not exist' errors map to 404."""
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(NAZManError)
async def nazman_error_handler(request: Request, exc: NAZManError):
    """Convert domain errors into a 400 with a meaningful detail message."""
    return JSONResponse(status_code=400, content={"detail": str(exc)})

# Mount static files
static_path = Path(__file__).parent.parent / "static"
app.mount("/static", StaticFiles(directory=str(static_path)), name="static")

# Setup templates
templates_path = Path(__file__).parent.parent / "templates"
templates = Jinja2Templates(directory=str(templates_path))

# Include API routers
app.include_router(system_router)
app.include_router(health_router)
app.include_router(disks_router)
app.include_router(pools_router)
app.include_router(datasets_router)
app.include_router(nfs_router)
app.include_router(smb_router)
app.include_router(snapshots_router)
app.include_router(backup_router)
app.include_router(backup_groups_router)
# Heartbeat first: it is token-authenticated (no admin session), unlike the
# JWT-guarded PC backup admin routes that share the same prefix.
app.include_router(pc_backup_heartbeat_router)
app.include_router(pc_backups_router)
app.include_router(zfs_backup_router)
app.include_router(system_restore_router)
app.include_router(metrics_router)
app.include_router(auth_router)
app.include_router(alerts_router)
app.include_router(notifications_router)
app.include_router(tasks_router)


# Web UI routes
@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    """Redirect to dashboard."""
    return templates.TemplateResponse(request, "dashboard.html")


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Dashboard page."""
    return templates.TemplateResponse(request, "dashboard.html")


@app.get("/disks", response_class=HTMLResponse)
async def disks_page(request: Request):
    """Disks management page."""
    return templates.TemplateResponse(request, "disks.html")


@app.get("/pools", response_class=HTMLResponse)
async def pools_page(request: Request):
    """Pools management page."""
    return templates.TemplateResponse(request, "pools.html")


@app.get("/datasets", response_class=HTMLResponse)
async def datasets_page(request: Request):
    """Datasets management page."""
    return templates.TemplateResponse(request, "datasets.html")


@app.get("/nfs", response_class=HTMLResponse)
async def nfs_page(request: Request):
    """NFS management page."""
    return templates.TemplateResponse(request, "nfs.html")


@app.get("/smb", response_class=HTMLResponse)
async def smb_page(request: Request):
    """SMB management page."""
    return templates.TemplateResponse(request, "smb.html")


@app.get("/snapshots", response_class=HTMLResponse)
async def snapshots_page(request: Request):
    """Snapshots management page."""
    return templates.TemplateResponse(request, "snapshots.html")


@app.get("/backup", response_class=HTMLResponse)
async def backup_page(request: Request):
    """Backup management page."""
    return templates.TemplateResponse(request, "backup.html")


@app.get("/pc-backups", response_class=HTMLResponse)
async def pc_backups_page(request: Request):
    """PC backup management page."""
    return templates.TemplateResponse(request, "pc_backups.html")


@app.get("/restore", response_class=HTMLResponse)
async def restore_page(request: Request):
    """Restore / system rebuild page."""
    return templates.TemplateResponse(request, "restore.html")


def _pc_backup_guide_page(request: Request, slug: str, title: str):
    """Render a standalone PC backup guide.

    Deliberately does not extend base.html: the audience has no NAZMan
    account, so the page must not carry the app shell or its login gate.
    """
    source = load_guide_md(slug)
    if source is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Guide page not found")
    return templates.TemplateResponse(request, "pc_backup_guide.html", {
        "title": title,
        "content": render_guide_md(source),
    })


@app.get("/pc-backup-guide", response_class=HTMLResponse)
async def pc_backup_guide_page(request: Request):
    """Standalone PC backup guide for PC users (Ubuntu/Linux)."""
    return _pc_backup_guide_page(
        request, "pc-backup-user", "Back Up Your PC (Ubuntu)"
    )


@app.get("/pc-backup-guide-windows", response_class=HTMLResponse)
async def pc_backup_guide_windows_page(request: Request):
    """Standalone PC backup guide for Windows 11 users (see above)."""
    return _pc_backup_guide_page(
        request, "pc-backup-user-windows", "Back Up Your PC (Windows 11)"
    )


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    """Settings page."""
    return templates.TemplateResponse(request, "settings.html")


@app.get("/events", response_class=HTMLResponse)
async def events_page(request: Request):
    """Command log / events page."""
    return templates.TemplateResponse(request, "events.html")


@app.get("/monitoring", response_class=HTMLResponse)
async def monitoring_page(request: Request):
    """Performance monitoring page."""
    return templates.TemplateResponse(request, "monitoring.html")


@app.get("/guide", response_class=HTMLResponse)
@app.get("/guide/{page}", response_class=HTMLResponse)
async def guide_page(request: Request, page: str = "overview"):
    """User guide pages rendered from the docs/ markdown sources."""
    ctx = guide_page_context(page)
    if ctx is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Guide page not found")
    return templates.TemplateResponse(request, "guide.html", ctx)
