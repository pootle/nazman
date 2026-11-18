import pytest
from pathlib import Path
from unittest.mock import AsyncMock
from nazman.wiring import get_backup_manager, get_backup_group_service
from tests.conftest import override_manager


@pytest.mark.asyncio
async def test_list_config_bundles_empty(client):
    with override_manager(get_backup_manager) as mock:
        mock.find_config_bundles = lambda db: []
        response = client.get("/api/backup/bundles")
        assert response.status_code == 200
        assert response.json() == []


@pytest.mark.asyncio
async def test_list_config_bundles(client):
    with override_manager(get_backup_manager) as mock:
        mock.find_config_bundles = lambda db: [
            {"id": "20260101-000000", "message": "Auto", "volume_root": "/mnt/backup/AAA"},
        ]
        response = client.get("/api/backup/bundles")
        assert response.status_code == 200
        data = response.json()
        assert data[0]["id"] == "20260101-000000"
        assert data[0]["volume_root"] == "/mnt/backup/AAA"


@pytest.mark.asyncio
async def test_restore_backup(client):
    with override_manager(get_backup_manager) as mock:
        mock.restore_configuration = AsyncMock(return_value=True)
        response = client.post("/api/backup/restore", json={"commit_hash": "20260101-000000"})
        assert response.status_code == 200
        assert "restored" in response.json()["message"]


@pytest.mark.asyncio
async def test_restore_backup_failure(client):
    with override_manager(get_backup_manager) as mock:
        mock.restore_configuration = AsyncMock(return_value=False)
        response = client.post("/api/backup/restore", json={"commit_hash": "nonexistent"})
        assert response.status_code == 200
        assert "failed" in response.json()["message"]


def test_backup_page_renders(client):
    resp = client.get("/backup")
    assert resp.status_code == 200
    assert "Backup Disks" in resp.text
    assert "Backup Groups" in resp.text
    assert "backup-groups" in resp.text
    # The per-dataset schedule panel is gone; groups hold the datasets now.
    assert "upsertBackupSchedule" not in resp.text
    # The group modal must fetch its dataset list from a live endpoint.
    assert "getDatasets()" in resp.text
    assert "backup-zfs/datasets" not in resp.text
    # Running sessions get a live progress bar.
    assert "sessionProgressCell" in resp.text
    assert "<th>Progress</th>" in resp.text
    # Waiting sessions get an answerable prompt.
    assert "sessionPromptPanel" in resp.text
    assert "respondBackupPrompt" in resp.text


def test_backup_page_script_has_no_phantom_functions(client):
    """Every function the disks panel calls on load must actually exist.

    A reference to a renamed-away function made the whole panel report
    "Failed to load backup disks" even though every API call succeeded.
    """
    resp = client.get("/backup")
    source = resp.text.split("<script>", 1)[1].split("</script>", 1)[0]
    for name in ("loadBackupDisks", "renderBackupDisks", "loadBackupGroups",
                 "loadBackupSessions", "renderBackupDisks", "setActiveDisk"):
        assert f"function {name}" in source or f"async function {name}" in source
    assert "renderBackupDatasets" not in source


def test_backup_page_wipe_warning_lists_disk_usage(client):
    """The confirm dialog names what a wipe would destroy (sets/RAID/foreign)."""
    resp = client.get("/backup")
    assert resp.status_code == 200
    assert "info.partitions" in resp.text
    assert "backupDiskRaidInfo" in resp.text
    assert "not managed by NAZMan" in resp.text
    assert "This disk is the " in resp.text
    assert "This disk is a " in resp.text


@pytest.mark.asyncio
async def test_activate_backup_disk_route(client):
    with override_manager(get_backup_group_service) as svc:
        svc.set_active_disk = AsyncMock(return_value={
            "id": 2, "active_disk_id": 41, "disks": [{"id": 40, "is_active": False},
                                                      {"id": 41, "is_active": True}],
        })
        response = client.post("/api/backup-groups/1/sets/2/disks/41/activate")
    assert response.status_code == 200
    assert response.json()["active_disk_id"] == 41
    svc.set_active_disk.assert_awaited_once()


@pytest.mark.asyncio
async def test_respond_to_waiting_session_prompt(client, db_session):
    """The prompt endpoint delivers the answer to the parked session worker."""
    import asyncio

    from nazman.models.backup_zfs import BackupGroup, BackupSession
    from nazman.wiring import get_container

    group = BackupGroup(name="Prompted")
    db_session.add(group)
    db_session.commit()
    session = BackupSession(
        group_id=group.id, trigger="full", status="waiting",
        phase="awaiting_disk", error="No usable disk in backup set set 1.",
    )
    db_session.add(session)
    db_session.commit()

    svc = get_container().backup_groups
    svc._prompts[session.id] = {
        "event": asyncio.Event(), "response": None,
        "options": ["retry", "skip", "abort"],
    }
    try:
        resp = client.post(
            f"/api/backup-groups/sessions/{session.id}/respond",
            json={"action": "skip"},
        )
        assert resp.status_code == 200
        assert resp.json()["action"] == "skip"
        assert svc._prompts[session.id]["response"] == "skip"

        resp = client.post(
            f"/api/backup-groups/sessions/{session.id}/respond",
            json={"action": "defer"},
        )
        assert resp.status_code == 400
        assert "Allowed responses" in resp.json()["detail"]
    finally:
        svc._prompts.pop(session.id, None)

    # A session that is not waiting cannot be answered.
    session.status = "success"
    db_session.commit()
    resp = client.post(
        f"/api/backup-groups/sessions/{session.id}/respond",
        json={"action": "retry"},
    )
    assert resp.status_code == 400
    assert "not waiting" in resp.json()["detail"]

    resp = client.post("/api/backup-groups/sessions/99999/respond", json={"action": "retry"})
    assert resp.status_code == 400


def test_frontend_calls_no_removed_backup_endpoints():
    """api.js is loaded by every page, so a stale binding there breaks silently.

    The schedule and per-dataset backup endpoints went away with backup groups.
    """
    source = (Path(__file__).resolve().parents[1] / "static" / "js" / "api.js").read_text()
    for dead in ("/api/backup-zfs/schedules", "/api/backup-zfs/datasets", "listBackupableDatasets"):
        assert dead not in source, dead
    assert "/api/backup-groups" in source
    assert "getDatasets" in source


def test_restore_page_renders(client):
    resp = client.get("/restore")
    assert resp.status_code == 200
    assert "Rebuild This System" in resp.text


@pytest.mark.asyncio
async def test_get_set_backups_endpoint(client, db_session):
    """The set's Backups popup endpoint is wired to the service."""
    from nazman.models.backup_zfs import BackupGroup, BackupSet

    group = BackupGroup(name="SetBackedUp")
    db_session.add(group)
    db_session.commit()
    bset = BackupSet(group_id=group.id, position=0, label="set 1")
    db_session.add(bset)
    db_session.commit()

    with override_manager(get_backup_group_service) as mock:
        mock.list_set_backups = AsyncMock(return_value={
            "set_id": bset.id, "label": "set 1", "backups": [],
            "total_bytes": 0, "config_backups": [],
        })
        response = client.get(f"/api/backup-groups/{group.id}/sets/{bset.id}/backups")
        assert response.status_code == 200, response.text
        assert response.json()["label"] == "set 1"
        mock.list_set_backups.assert_awaited_once()
        assert mock.list_set_backups.await_args.args[1] == bset.id


@pytest.mark.asyncio
async def test_get_set_backups_unknown_set(client, db_session):
    from nazman.models.backup_zfs import BackupGroup

    group = BackupGroup(name="SetBackedUpBare")
    db_session.add(group)
    db_session.commit()
    response = client.get(f"/api/backup-groups/{group.id}/sets/99999/backups")
    assert response.status_code == 400
