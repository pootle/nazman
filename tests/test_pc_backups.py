import shutil
import subprocess

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from nazman.models.backup_zfs import BackupGroup, BackupGroupDataset
from nazman.models.pc_backup import PcBackupEntry
from nazman.services.pc_backup_service import PcBackupService
from nazman.utils.exceptions import NfsError, NotFoundError, SmbError, ValidationError
from nazman.wiring import get_pc_backup_service

from tests.conftest import override_manager

RUN_ZFS = "nazman.services.pc_backup_service.run_zfs"


def _service(zfs=None, nfs=None, snapshot=None, smb=None):
    return PcBackupService(
        zfs=zfs if zfs is not None else AsyncMock(),
        nfs=nfs if nfs is not None else AsyncMock(),
        snapshot=snapshot if snapshot is not None else AsyncMock(),
        smb=smb if smb is not None else AsyncMock(),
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

    # Every missing level top-down: parent, per-user intermediate, leaf.
    assert zfs.create_dataset.await_count == 3
    parent_call, user_call, child_call = zfs.create_dataset.await_args_list
    assert parent_call.args[1:3] == ("userbackups", "tank")
    assert user_call.args[1:3] == ("userbackups/alice", "tank")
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
async def test_create_entry_creates_missing_user_level(db_session):
    # Regression: zfs create refuses a dataset whose *direct* parent is
    # missing, so the per-user level must be created between an existing
    # parent and the leaf — not skipped.
    zfs = AsyncMock()
    zfs.dataset_exists = AsyncMock(
        side_effect=lambda name: name == "tank/userbackups"
    )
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
    # The existing parent is skipped; the user level and leaf are created,
    # in that order.
    assert zfs.create_dataset.await_count == 2
    user_call, child_call = zfs.create_dataset.await_args_list
    assert user_call.args[1:3] == ("userbackups/alice", "tank")
    assert child_call.args[1:3] == ("userbackups/alice/laptop", "tank")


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


@pytest.mark.asyncio
async def test_create_entry_rejects_unknown_platform(db_session):
    service = _service()
    with pytest.raises(ValidationError, match="Platform must be one of"):
        await service.create_entry(
            db_session,
            name="alice-laptop",
            username="alice",
            pc_label="laptop",
            parent_dataset="tank/userbackups",
            platform="macos",
        )


def _windows_smb(shares=None):
    smb = AsyncMock()
    smb.is_server_present = MagicMock(return_value=True)
    smb.list_shares = MagicMock(return_value=shares or [])
    return smb


@pytest.mark.asyncio
async def test_create_entry_windows_provisions_share_and_account(db_session):
    zfs = AsyncMock()
    zfs.dataset_exists = AsyncMock(return_value=False)
    nfs = AsyncMock()
    smb = _windows_smb()
    service = _service(zfs=zfs, nfs=nfs, smb=smb)

    entry = await service.create_entry(
        db_session,
        name="alice-laptop",
        username="alice",
        pc_label="laptop",
        parent_dataset="tank/userbackups",
        platform="windows",
    )

    assert entry.platform == "windows"
    assert entry.smb_user and entry.smb_user.startswith("pc-")
    assert len(entry.smb_user) <= 30
    assert entry.smb_password
    nfs.set_export.assert_not_awaited()

    smb.ensure_user.assert_awaited_once()
    user_arg, password_arg = smb.ensure_user.await_args.args
    assert user_arg == entry.smb_user
    assert password_arg == entry.smb_password

    smb.set_share.assert_awaited_once()
    share_args = smb.set_share.await_args
    assert share_args.args[1] == "tank/userbackups/alice/laptop"
    assert share_args.kwargs["share_name"] == "alice_laptop"
    assert share_args.kwargs["valid_users"] == entry.smb_user


@pytest.mark.asyncio
async def test_create_entry_windows_requires_samba(db_session):
    zfs = AsyncMock()
    smb = _windows_smb()
    smb.is_server_present = MagicMock(return_value=False)
    service = _service(zfs=zfs, smb=smb)

    with pytest.raises(SmbError, match="Samba"):
        await service.create_entry(
            db_session,
            name="alice-laptop",
            username="alice",
            pc_label="laptop",
            parent_dataset="tank/userbackups",
            platform="windows",
        )

    zfs.create_dataset.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_entry_windows_rejects_duplicate_user_pc(db_session):
    _entry(db_session, platform="windows")
    smb = _windows_smb()
    service = _service(smb=smb)

    with pytest.raises(ValidationError, match="already used"):
        await service.create_entry(
            db_session,
            name="alice-laptop-2",
            username="alice",
            pc_label="laptop",
            parent_dataset="tank/otherbackups",
            platform="windows",
        )
    smb.ensure_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_entry_windows_rejects_share_name_taken_by_other_share(db_session):
    smb = _windows_smb(shares=[{
        "share_name": "alice_laptop",
        "dataset_name": "tank/media",
    }])
    service = _service(smb=smb)

    with pytest.raises(ValidationError, match="already used"):
        await service.create_entry(
            db_session,
            name="alice-laptop",
            username="alice",
            pc_label="laptop",
            parent_dataset="tank/userbackups",
            platform="windows",
        )


@pytest.mark.asyncio
async def test_create_entry_windows_cleans_up_on_share_failure(db_session):
    zfs = AsyncMock()
    zfs.dataset_exists = AsyncMock(
        side_effect=lambda name: name == "tank/userbackups"
    )
    smb = _windows_smb()
    smb.set_share = AsyncMock(side_effect=SmbError("testparm rejected"))
    service = _service(zfs=zfs, smb=smb)

    with patch(RUN_ZFS, new_callable=AsyncMock) as run_zfs:
        with pytest.raises(SmbError):
            await service.create_entry(
                db_session,
                name="alice-laptop",
                username="alice",
                pc_label="laptop",
                parent_dataset="tank/userbackups",
                platform="windows",
            )

    # The child dataset is destroyed again and the Samba account removed;
    # no share existed, so delete_share is not called.
    destroys = [c for c in run_zfs.await_args_list if c.args[0] == "destroy"]
    assert len(destroys) == 1
    assert destroys[0].args[1:3] == ("-R", "tank/userbackups/alice/laptop")
    smb.delete_user.assert_awaited_once()
    smb.delete_share.assert_not_awaited()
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


@pytest.mark.asyncio
async def test_delete_entry_windows_removes_share_and_account(db_session):
    entry = _entry(
        db_session,
        platform="windows",
        smb_user="pc-alice-laptop-a1b2c3",
        smb_password="pw",
    )
    smb = AsyncMock()
    nfs = AsyncMock()
    service = _service(nfs=nfs, smb=smb)

    with patch(RUN_ZFS, new_callable=AsyncMock):
        result = await service.delete_entry(db_session, entry.id)

    assert result == {"deleted": entry.id, "dataset_destroyed": False}
    smb.delete_share.assert_awaited_once_with(db_session, entry.dataset)
    smb.delete_user.assert_awaited_once_with("pc-alice-laptop-a1b2c3")
    nfs.delete_export.assert_not_awaited()
    assert db_session.get(PcBackupEntry, entry.id) is None


@pytest.mark.asyncio
async def test_delete_entry_linux_ignores_smb(db_session):
    entry = _entry(db_session)
    smb = AsyncMock()
    service = _service(smb=smb)

    with patch(RUN_ZFS, new_callable=AsyncMock):
        await service.delete_entry(db_session, entry.id)

    smb.delete_share.assert_not_awaited()
    smb.delete_user.assert_not_awaited()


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
async def test_record_heartbeat_success_journals_notification(db_session):
    entry = _entry(db_session)
    snapshot = AsyncMock()
    service = _service(snapshot=snapshot)

    with patch(RUN_ZFS, new_callable=AsyncMock) as run_zfs:
        run_zfs.return_value = ("", "", 0)
        with patch("nazman.services.pc_backup_service.notification_store") as store:
            await service.record_heartbeat(
                db_session, entry, status="success", bytes_transferred=1234
            )

    store.add.assert_called_once()
    kwargs = store.add.call_args.kwargs
    assert kwargs["level"] == "success"
    assert kwargs["bytes"] == 1234
    assert entry.name in kwargs["message"]
    assert kwargs["source"] == "pc-backup"


@pytest.mark.asyncio
async def test_record_heartbeat_snapshot_failure_noted_in_notification(db_session):
    entry = _entry(db_session)
    snapshot = AsyncMock()
    snapshot.create_snapshot = AsyncMock(side_effect=RuntimeError("boom"))
    service = _service(snapshot=snapshot)

    with patch("nazman.services.pc_backup_service.notification_store") as store:
        await service.record_heartbeat(db_session, entry, status="success")

    kwargs = store.add.call_args.kwargs
    assert kwargs["level"] == "success"
    assert "snapshot failed" in kwargs["message"]


@pytest.mark.asyncio
async def test_record_heartbeat_error_journals_notification(db_session):
    entry = _entry(db_session)
    snapshot = AsyncMock()
    service = _service(snapshot=snapshot)

    with patch("nazman.services.pc_backup_service.notification_store") as store:
        await service.record_heartbeat(
            db_session, entry, status="error", error="rsync failed"
        )

    store.add.assert_called_once()
    kwargs = store.add.call_args.kwargs
    assert kwargs["level"] == "error"
    assert "rsync failed" in kwargs["message"]


@pytest.mark.asyncio
async def test_record_heartbeat_success_journal_shows_changed_bytes(db_session):
    entry = _entry(db_session)
    service = _service(snapshot=AsyncMock())

    with patch("nazman.services.pc_backup_service.notification_store") as store:
        await service.record_heartbeat(
            db_session, entry, status="success", bytes_transferred=1234,
            changed_bytes=2 * 1024 ** 3,
        )

    kwargs = store.add.call_args.kwargs
    assert "2.0 GB new or changed" in kwargs["message"]
    # The bell's bytes meta stays the total size, not the run delta.
    assert kwargs["bytes"] == 1234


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


def test_render_windows_script_substitutes_all_placeholders(db_session):
    entry = _entry(
        db_session,
        name="O'Brien's-laptop",
        platform="windows",
        smb_user="pc-alice-laptop-a1b2c3",
        smb_password="pw123",
    )
    service = _service()

    script = service.render_script(
        entry, nas_host="10.0.0.5", server_url="http://10.0.0.5:8080"
    )

    assert "@@" not in script
    assert entry.token in script
    assert "10.0.0.5" in script
    assert "/api/pc-backups/heartbeat" in script
    # Single quotes are doubled for PowerShell single-quoted strings.
    assert "O''Brien''s-laptop" in script
    assert "$ShareName   = 'alice_laptop'" in script
    assert "$SmbUser     = 'pc-alice-laptop-a1b2c3'" in script
    assert "$SmbPassword = 'pw123'" in script
    for needle in ("robocopy", "Invoke-RestMethod", "Register-ScheduledTask",
                   "net use", "--install-scheduler", "--install-shortcut",
                   "--remove-shortcut", "Show-Toast", "Write-Stamped",
                   "Windows.UI.Notifications", "Start Menu", "WScript.Shell",
                   "Check-SettingsChanges", "Get-SourceWarning",
                   "Get-FileHash", "System.IO.DriveInfo", "Tee-Object",
                   "changed_bytes"):
        assert needle in script, needle
    # One toast per run lifecycle point: start, connect failure, copy
    # failure, success.
    assert script.count("Show-Toast '") == 4
    assert "rsync" not in script


def test_rendered_windows_script_is_valid_powershell(db_session, tmp_path):
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("pwsh not installed")
    entry = _entry(
        db_session,
        name="O'Brien's-laptop",
        platform="windows",
        smb_user="pc-alice-laptop-a1b2c3",
        smb_password="pw123",
    )
    service = _service()

    script = service.render_script(
        entry, nas_host="10.0.0.5", server_url="http://10.0.0.5:8080"
    )
    path = tmp_path / "nazman-backup.ps1"
    path.write_text(script, encoding="utf-8")

    # Parse only: exit before executing anything.
    parse_cmd = (
        "$errors = $null; "
        "[System.Management.Automation.Language.Parser]::"
        "ParseFile('" + str(path) + "', [ref]$null, [ref]$errors) | Out-Null; "
        "if ($errors) { $errors | ForEach-Object { $_.Message }; exit 1 }"
    )
    result = subprocess.run(
        [pwsh, "-NoProfile", "-Command", parse_cmd],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_describe_windows_includes_platform_and_share(db_session):
    entry = _entry(
        db_session, platform="windows", smb_user="pc-alice-laptop-a1b2c3"
    )
    service = _service()

    info = service.describe(db_session, entry)
    assert info["platform"] == "windows"
    assert info["smb_share"] == "alice_laptop"


def test_describe_linux_has_no_smb_share(db_session):
    entry = _entry(db_session)
    service = _service()

    info = service.describe(db_session, entry)
    assert info["platform"] == "linux"
    assert info["smb_share"] is None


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
    assert kwargs["platform"] == "linux"


@pytest.mark.asyncio
async def test_api_create_entry_passes_platform(client):
    entry = PcBackupEntry(
        name="alice-laptop", username="alice", pc_label="laptop",
        dataset="tank/userbackups/alice/laptop",
        parent_dataset="tank/userbackups", token="t", platform="windows",
    )
    with override_manager(get_pc_backup_service) as mock:
        mock.create_entry = AsyncMock(return_value=entry)
        mock.describe = MagicMock(return_value={"id": 1, "platform": "windows"})
        resp = client.post("/api/pc-backups", json={
            "name": "alice-laptop",
            "username": "alice",
            "pc_label": "laptop",
            "parent_dataset": "tank/userbackups",
            "platform": "windows",
        })
    assert resp.status_code == 201
    assert mock.create_entry.await_args.kwargs["platform"] == "windows"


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


@pytest.mark.asyncio
async def test_api_script_download_windows_is_ps1(client):
    entry = PcBackupEntry(
        name="alice-laptop", username="alice", pc_label="laptop",
        dataset="tank/userbackups/alice/laptop",
        parent_dataset="tank/userbackups", token="t", platform="windows",
    )
    with override_manager(get_pc_backup_service) as mock:
        mock.get_entry = MagicMock(return_value=entry)
        mock.render_script = MagicMock(return_value="$ErrorActionPreference = 'Stop'\n")
        resp = client.get("/api/pc-backups/1/script")
    assert resp.status_code == 200
    disposition = resp.headers["content-disposition"]
    assert "attachment" in disposition
    assert 'filename="nazman-backup.ps1"' in disposition
    assert "alice-laptop.ps1" not in disposition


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
            json={"token": "tok", "status": "success", "bytes": 42,
                  "changed_bytes": 7},
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    kwargs = mock.record_heartbeat.await_args.kwargs
    assert kwargs["status"] == "success"
    assert kwargs["bytes_transferred"] == 42
    assert kwargs["changed_bytes"] == 7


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


def test_pc_backup_windows_guide_is_standalone(client):
    resp = client.get("/pc-backup-guide-windows")
    assert resp.status_code == 200
    assert "Back Up Your PC (Windows 11)" in resp.text
    assert "robocopy" in resp.text
    assert "nav-item" not in resp.text