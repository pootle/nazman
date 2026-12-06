import subprocess

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from nazman.models.backup_zfs import BackupGroup, BackupGroupDataset
from nazman.models.pc_backup import PcBackupEntry
from nazman.services.pc_backup_service import PcBackupService
from nazman.utils.exceptions import NfsError, NotFoundError, ValidationError
from nazman.wiring import get_pc_backup_service

from tests.conftest import override_manager

RUN_ZFS = "nazman.services.pc_backup_service.run_zfs"


def _service(zfs=None, nfs=None, snapshot=None):
    return PcBackupService(
        zfs=zfs if zfs is not None else AsyncMock(),
        nfs=nfs if nfs is not None else AsyncMock(),
        snapshot=snapshot if snapshot is not None else AsyncMock(),
    )


def _entry(db, **overrides):
    defaults = dict(
        name="alice-laptop",
        username="alice",
        pc_label="laptop",
        dataset="tank/userbackups/alice/laptop",
        parent_dataset="tank/userbackups",
        client_spec="*",
        token="tok123",
        snapshot_on_finish=True,
        retention=72,
    )
    defaults.update(overrides)
    entry = PcBackupEntry(**defaults)
    db.add(entry)
    db.commit()
    return entry


# ── Service: provisioning ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_entry_provisions_parent_child_and_export(db_session):
    zfs = AsyncMock()
    zfs.dataset_exists = AsyncMock(return_value=False)
    nfs = AsyncMock()
    service = _service(zfs=zfs, nfs=nfs)

    entry = await service.create_entry(
        db_session,
        name="alice-laptop",
        username="alice",
        pc_label="laptop",
        parent_dataset="tank/userbackups",
    )

    assert entry.dataset == "tank/userbackups/alice/laptop"
    assert entry.token
    assert entry.client_spec == "*"

    # Parent first (relative to the pool), then the child dataset.
    assert zfs.create_dataset.await_count == 2
    parent_call, child_call = zfs.create_dataset.await_args_list
    assert parent_call.args[1:3] == ("userbackups", "tank")
    assert child_call.args[1:3] == ("userbackups/alice/laptop", "tank")

    nfs.set_export.assert_awaited_once()
    export_args = nfs.set_export.await_args
    assert export_args.args[1] == "tank/userbackups/alice/laptop"
    assert export_args.kwargs["client_spec"] == "*"


@pytest.mark.asyncio
async def test_create_entry_reuses_existing_datasets(db_session):
    zfs = AsyncMock()
    zfs.dataset_exists = AsyncMock(return_value=True)
    nfs = AsyncMock()
    service = _service(zfs=zfs, nfs=nfs)

    entry = await service.create_entry(
        db_session,
        name="alice-desktop",
        username="alice",
        pc_label="desktop",
        parent_dataset="tank/userbackups",
    )

    zfs.create_dataset.assert_not_awaited()
    nfs.set_export.assert_awaited_once()
    assert entry.dataset == "tank/userbackups/alice/desktop"


@pytest.mark.asyncio
async def test_create_entry_rejects_duplicate_name(db_session):
    _entry(db_session)
    service = _service()
    with pytest.raises(ValidationError, match="already exists"):
        await service.create_entry(
            db_session,
            name="alice-laptop",
            username="bob",
            pc_label="desktop",
            parent_dataset="tank/userbackups",
        )


@pytest.mark.asyncio
async def test_create_entry_rejects_invalid_component(db_session):
    service = _service()
    with pytest.raises(ValidationError):
        await service.create_entry(
            db_session,
            name="bad",
            username="not valid",
            pc_label="laptop",
            parent_dataset="tank/userbackups",
        )


@pytest.mark.asyncio
async def test_create_entry_cleans_up_child_when_export_fails(db_session):
    zfs = AsyncMock()
    # Parent exists; the child does not, so a child gets created first.
    zfs.dataset_exists = AsyncMock(
        side_effect=lambda name: name == "tank/userbackups"
    )
    nfs = AsyncMock()
    nfs.set_export = AsyncMock(side_effect=NfsError("nfs server missing"))
    service = _service(zfs=zfs, nfs=nfs)

    with patch(RUN_ZFS, new_callable=AsyncMock) as run_zfs:
        with pytest.raises(NfsError):
            await service.create_entry(
                db_session,
                name="alice-laptop",
                username="alice",
                pc_label="laptop",
                parent_dataset="tank/userbackups",
            )

    destroys = [c for c in run_zfs.await_args_list if c.args[0] == "destroy"]
    assert len(destroys) == 1
    assert destroys[0].args[1:3] == ("-R", "tank/userbackups/alice/laptop")
    assert db_session.query(PcBackupEntry).count() == 0


# ── Service: delete ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_entry_keeps_dataset_by_default(db_session):
    entry = _entry(db_session)
    nfs = AsyncMock()
    service = _service(nfs=nfs)

    with patch(RUN_ZFS, new_callable=AsyncMock) as run_zfs:
        result = await service.delete_entry(db_session, entry.id)

    assert result == {"deleted": entry.id, "dataset_destroyed": False}
    run_zfs.assert_not_awaited()
    nfs.delete_export.assert_awaited_once()
    assert db_session.get(PcBackupEntry, entry.id) is None


@pytest.mark.asyncio
async def test_delete_entry_destroys_dataset_when_asked(db_session):
    entry = _entry(db_session)
    service = _service()

    with patch(RUN_ZFS, new_callable=AsyncMock) as run_zfs:
        run_zfs.return_value = ("", "", 0)
        result = await service.delete_entry(
            db_session, entry.id, destroy_dataset=True
        )

    assert result["dataset_destroyed"] is True
    destroy_calls = [c for c in run_zfs.await_args_list if c.args[0] == "destroy"]
    assert destroy_calls[0].args[1:3] == ("-R", "tank/userbackups/alice/laptop")


@pytest.mark.asyncio
async def test_delete_entry_missing_raises_not_found(db_session):
    service = _service()
    with pytest.raises(NotFoundError):
        await service.delete_entry(db_session, 999)


# ── Service: heartbeat + snapshots + retention ───────────────────────────


@pytest.mark.asyncio
async def test_record_heartbeat_success_snapshots_entry(db_session):
    entry = _entry(db_session)
    snapshot = AsyncMock()
    service = _service(snapshot=snapshot)

    with patch(RUN_ZFS, new_callable=AsyncMock) as run_zfs:
        run_zfs.return_value = ("", "", 0)
        await service.record_heartbeat(
            db_session, entry, status="success", bytes_transferred=1234
        )

    assert entry.last_status == "success"
    assert entry.last_bytes == 1234
    assert entry.last_seen_at is not None
    assert entry.last_error is None

    snapshot.create_snapshot.assert_awaited_once()
    snap_args = snapshot.create_snapshot.await_args
    assert snap_args.args[1] == "tank/userbackups/alice/laptop"
    assert snap_args.args[2].startswith("auto-")


@pytest.mark.asyncio
async def test_record_heartbeat_error_status_does_not_snapshot(db_session):
    entry = _entry(db_session)
    snapshot = AsyncMock()
    service = _service(snapshot=snapshot)

    await service.record_heartbeat(
        db_session, entry, status="error", error="rsync failed"
    )

    assert entry.last_status == "error"
    assert entry.last_error == "rsync failed"
    snapshot.create_snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_heartbeat_snapshot_disabled_does_not_snapshot(db_session):
    entry = _entry(db_session, snapshot_on_finish=False)
    snapshot = AsyncMock()
    service = _service(snapshot=snapshot)

    await service.record_heartbeat(db_session, entry, status="success")

    snapshot.create_snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_heartbeat_snapshot_failure_is_recorded_not_raised(db_session):
    entry = _entry(db_session)
    snapshot = AsyncMock()
    snapshot.create_snapshot = AsyncMock(side_effect=RuntimeError("boom"))
    service = _service(snapshot=snapshot)

    await service.record_heartbeat(db_session, entry, status="success")

    assert entry.last_status == "success"
    assert "snapshot failed" in entry.last_error


@pytest.mark.asyncio
async def test_retention_prunes_only_old_auto_snapshots(db_session):
    ds = "tank/userbackups/alice/laptop"
    listing = "\n".join([
        f"{ds}@auto-20250103-020000",
        f"{ds}@auto-20250102-020000",
        f"{ds}@auto-20250101-020000",
        f"{ds}@manual-backup",
    ])
    service = _service()

    with patch(RUN_ZFS, new_callable=AsyncMock) as run_zfs:
        run_zfs.return_value = (listing, "", 0)
        await service._apply_retention(ds, 2)

    destroyed = [c.args[1] for c in run_zfs.await_args_list if c.args[0] == "destroy"]
    assert destroyed == [f"{ds}@auto-20250101-020000"]


# ── Service: script generation + coverage ────────────────────────────────


def test_render_script_substitutes_all_placeholders(db_session):
    entry = _entry(db_session)
    service = _service()

    script = service.render_script(
        entry, nas_host="10.0.0.5", server_url="http://10.0.0.5:8080"
    )

    assert "@@" not in script
    assert "tank/userbackups/alice/laptop" in script
    assert entry.token in script
    assert "10.0.0.5" in script
    assert "/api/pc-backups/heartbeat" in script
    assert "alice-laptop" in script


def test_rendered_script_is_valid_bash(db_session, tmp_path):
    entry = _entry(db_session)
    service = _service()

    script = service.render_script(
        entry, nas_host="10.0.0.5", server_url="http://10.0.0.5:8080"
    )
    path = tmp_path / "nazman-backup.sh"
    path.write_text(script)

    result = subprocess.run(
        ["bash", "-n", str(path)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_nas_backup_groups_covers_ancestors_not_prefixes(db_session):
    offsite = BackupGroup(name="offsite")
    db_session.add(offsite)
    db_session.commit()
    db_session.add(
        BackupGroupDataset(group_id=offsite.id, dataset_name="tank/userbackups")
    )
    unrelated = BackupGroup(name="media-group")
    db_session.add(unrelated)
    db_session.commit()
    db_session.add(
        BackupGroupDataset(group_id=unrelated.id, dataset_name="tank/media")
    )
    db_session.commit()

    service = _service()
    # A group covering an ancestor of the dataset covers it (recursive send).
    assert service.nas_backup_groups(
        db_session, "tank/userbackups/alice/laptop"
    ) == ["offsite"]
    assert service.nas_backup_groups(db_session, "tank/userbackups") == ["offsite"]
    assert service.nas_backup_groups(db_session, "tank/other") == []
    # A sibling whose name merely starts with the group's name is not covered.
    assert service.nas_backup_groups(db_session, "tank/userbackups2/x") == []


# ── API: admin routes ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_api_list_entries(client):
    with override_manager(get_pc_backup_service) as mock:
        mock.list_entries = MagicMock(return_value=[])
        resp = client.get("/api/pc-backups")
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_api_list_entries_describes_each(client):
    with override_manager(get_pc_backup_service) as mock:
        mock.list_entries = MagicMock(return_value=["e1"])
        mock.describe = MagicMock(return_value={"id": 1, "name": "alice-laptop"})
        resp = client.get("/api/pc-backups")
    assert resp.status_code == 200
    assert resp.json() == [{"id": 1, "name": "alice-laptop"}]


@pytest.mark.asyncio
async def test_api_create_entry(client):
    entry = PcBackupEntry(
        name="alice-laptop", username="alice", pc_label="laptop",
        dataset="tank/userbackups/alice/laptop",
        parent_dataset="tank/userbackups", token="t",
    )
    with override_manager(get_pc_backup_service) as mock:
        mock.create_entry = AsyncMock(return_value=entry)
        mock.describe = MagicMock(return_value={"id": 1, "name": "alice-laptop"})
        resp = client.post("/api/pc-backups", json={
            "name": "alice-laptop",
            "username": "alice",
            "pc_label": "laptop",
            "parent_dataset": "tank/userbackups",
        })
    assert resp.status_code == 201
    assert resp.json()["name"] == "alice-laptop"
    kwargs = mock.create_entry.await_args.kwargs
    assert kwargs["username"] == "alice"
    assert kwargs["pc_label"] == "laptop"
    assert kwargs["parent_dataset"] == "tank/userbackups"


@pytest.mark.asyncio
async def test_api_create_entry_maps_validation_error_to_400(client):
    with override_manager(get_pc_backup_service) as mock:
        mock.create_entry = AsyncMock(
            side_effect=ValidationError("Name is required")
        )
        resp = client.post("/api/pc-backups", json={
            "name": "", "username": "alice", "pc_label": "laptop",
            "parent_dataset": "tank/userbackups",
        })
    assert resp.status_code == 400
    assert "Name is required" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_api_get_entry_missing_returns_404(client):
    with override_manager(get_pc_backup_service) as mock:
        mock.get_entry = MagicMock(
            side_effect=NotFoundError("PC backup entry 9 not found")
        )
        resp = client.get("/api/pc-backups/9")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_api_update_entry(client):
    entry = PcBackupEntry(
        name="renamed", username="alice", pc_label="laptop",
        dataset="tank/userbackups/alice/laptop",
        parent_dataset="tank/userbackups", token="t", retention=10,
    )
    with override_manager(get_pc_backup_service) as mock:
        mock.update_entry = AsyncMock(return_value=entry)
        mock.describe = MagicMock(return_value={"id": 1, "retention": 10})
        resp = client.patch("/api/pc-backups/1", json={"retention": 10})
    assert resp.status_code == 200
    assert resp.json()["retention"] == 10
    assert mock.update_entry.await_args.kwargs["retention"] == 10


@pytest.mark.asyncio
async def test_api_delete_entry_passes_destroy_flag(client):
    with override_manager(get_pc_backup_service) as mock:
        mock.delete_entry = AsyncMock(
            return_value={"deleted": 1, "dataset_destroyed": False}
        )
        resp = client.delete("/api/pc-backups/1")
        assert resp.status_code == 200
        assert mock.delete_entry.await_args.kwargs["destroy_dataset"] is False

        resp = client.delete("/api/pc-backups/1?destroy_dataset=true")
        assert resp.status_code == 200
        assert mock.delete_entry.await_args.kwargs["destroy_dataset"] is True


@pytest.mark.asyncio
async def test_api_script_download_is_attachment(client):
    entry = PcBackupEntry(
        name="alice-laptop", username="alice", pc_label="laptop",
        dataset="tank/userbackups/alice/laptop",
        parent_dataset="tank/userbackups", token="t",
    )
    with override_manager(get_pc_backup_service) as mock:
        mock.get_entry = MagicMock(return_value=entry)
        mock.render_script = MagicMock(return_value="#!/usr/bin/env bash\nexit 0\n")
        resp = client.get("/api/pc-backups/1/script")
    assert resp.status_code == 200
    disposition = resp.headers["content-disposition"]
    assert "attachment" in disposition
    assert "nazman-backup-alice-laptop.sh" in disposition
    assert resp.text.startswith("#!/usr/bin/env bash")


# ── API: heartbeat (token-authenticated, no admin session) ───────────────


@pytest.mark.asyncio
async def test_api_heartbeat_invalid_token_returns_401(client):
    with override_manager(get_pc_backup_service) as mock:
        mock.entry_by_token = MagicMock(return_value=None)
        resp = client.post(
            "/api/pc-backups/heartbeat",
            json={"token": "nope", "status": "success"},
        )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_api_heartbeat_empty_body_returns_401(client):
    with override_manager(get_pc_backup_service) as mock:
        mock.entry_by_token = MagicMock(return_value=None)
        resp = client.post("/api/pc-backups/heartbeat", json={})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_api_heartbeat_valid_token_records(client):
    entry = PcBackupEntry(
        name="alice-laptop", username="alice", pc_label="laptop",
        dataset="tank/userbackups/alice/laptop",
        parent_dataset="tank/userbackups", token="tok",
    )
    with override_manager(get_pc_backup_service) as mock:
        mock.entry_by_token = MagicMock(return_value=entry)
        mock.record_heartbeat = AsyncMock(return_value=entry)
        resp = client.post(
            "/api/pc-backups/heartbeat",
            json={"token": "tok", "status": "success", "bytes": 42},
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    kwargs = mock.record_heartbeat.await_args.kwargs
    assert kwargs["status"] == "success"
    assert kwargs["bytes_transferred"] == 42


# ── Pages ────────────────────────────────────────────────────────────────


def test_pc_backups_page_renders(client):
    resp = client.get("/pc-backups")
    assert resp.status_code == 200
    assert "PC Backup Entries" in resp.text


def test_pc_backup_user_guide_is_standalone(client):
    resp = client.get("/pc-backup-guide")
    assert resp.status_code == 200
    assert "Back Up Your PC" in resp.text
    # No app shell: the audience has no NAZMan account, so the page must not
    # carry the navigation (and its login modal) from base.html.
    assert "nav-item" not in resp.text