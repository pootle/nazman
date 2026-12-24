import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from nazman.models.backup_zfs import BackupGroup, BackupGroupDataset
from nazman.models.pc_backup import PcBackupEntry
from nazman.services.pc_backup_service import PcBackupService
from nazman.utils import pc_ssh
from nazman.utils.exceptions import NAZManError, NotFoundError, SmbError, ValidationError
from nazman.wiring import get_pc_backup_service

from tests.conftest import override_manager

PC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "B" * 43

RUN_ZFS = "nazman.services.pc_backup_service.run_zfs"


@pytest.fixture(autouse=True)
def _ssh_server_present(monkeypatch):
    monkeypatch.setattr(pc_ssh, "require_server", lambda: None)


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

    # Linux PCs connect over SSH, so nothing is exported to the network.
    nfs.set_export.assert_not_awaited()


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
async def test_create_entry_linux_needs_ssh_and_rsync(db_session, monkeypatch):
    monkeypatch.setattr(pc_ssh, "require_server", MagicMock(side_effect=NAZManError("needs rsync")))
    zfs = AsyncMock()
    with pytest.raises(NAZManError, match="needs rsync"):
        await _service(zfs=zfs).create_entry(
            db_session, name="alice-laptop", username="alice", pc_label="laptop",
            parent_dataset="tank/userbackups",
        )
    zfs.create_dataset.assert_not_awaited()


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
    assert entry.token in script
    assert "10.0.0.5" in script
    assert "post heartbeat" in script
    assert f"SSH_USER={pc_ssh.SSH_USER}" in script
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


# ── Linux: SSH access ────────────────────────────────────────────────────


def test_public_key_is_reduced_to_type_and_key():
    assert pc_ssh.parse_public_key(PC_KEY + " alice@laptop\n") == PC_KEY


@pytest.mark.parametrize("bad", [
    "", "ssh-rsa AAAA", "ssh-ed25519 short",
    'command="sh" ' + PC_KEY,
    PC_KEY + "\n" + PC_KEY,
])
def test_other_public_keys_are_refused(bad):
    with pytest.raises(ValidationError):
        pc_ssh.parse_public_key(bad)


def test_key_line_is_limited_to_the_folder():
    line = pc_ssh.authorized_line(7, "/main/my backups/al", PC_KEY)
    assert line == (
        "restrict,command=\"/usr/bin/rrsync -munge -no-lock '/main/my backups/al'\" "
        f"{PC_KEY} nazman-pc-7"
    )


@pytest.fixture
def ssh_home(tmp_path, monkeypatch):
    write = pc_ssh.write_authorized_keys
    monkeypatch.setattr(pc_ssh, "write_authorized_keys", lambda rows: write(rows, str(tmp_path)))
    monkeypatch.setattr(pc_ssh, "ensure_account", AsyncMock())
    monkeypatch.setattr(pc_ssh, "prepare_folder", AsyncMock())
    monkeypatch.setattr(pc_ssh, "host_keys", lambda: ["ssh-ed25519 HOST"])
    monkeypatch.setattr(
        "nazman.services.pc_backup_service.dataset_mountpoint",
        AsyncMock(side_effect=lambda dataset: f"/{dataset}"),
    )
    return tmp_path / ".ssh" / "authorized_keys"


async def test_register_key_opens_access_and_drops_the_old_export(db_session, ssh_home):
    nfs = AsyncMock()
    entry = _entry(db_session)

    assert await _service(nfs=nfs).register_key(db_session, entry, PC_KEY) == ["ssh-ed25519 HOST"]

    assert entry.ssh_public_key == PC_KEY
    assert ssh_home.read_text().count(PC_KEY) == 1
    assert "/tank/userbackups/alice/laptop" in ssh_home.read_text()
    nfs.delete_export.assert_awaited_once()


async def test_registering_again_replaces_the_key(db_session, ssh_home):
    entry = _entry(db_session, ssh_public_key=PC_KEY)
    new_key = PC_KEY[:-1] + "C"
    await _service().register_key(db_session, entry, new_key)
    assert PC_KEY not in ssh_home.read_text() and new_key in ssh_home.read_text()


async def test_register_key_refuses_windows_entries(db_session, ssh_home):
    entry = _entry(db_session, platform="windows")
    with pytest.raises(ValidationError):
        await _service().register_key(db_session, entry, PC_KEY)


async def test_deleting_an_entry_removes_only_its_key(db_session, ssh_home):
    other = PC_KEY[:-1] + "C"
    entry = _entry(db_session, ssh_public_key=PC_KEY)
    _entry(db_session, name="bob-pc", username="bob", dataset="tank/userbackups/bob/pc",
           token="tok2", ssh_public_key=other)
    await _service().delete_entry(db_session, entry.id)
    assert PC_KEY not in ssh_home.read_text() and other in ssh_home.read_text()


async def test_api_register_key(client):
    with override_manager(get_pc_backup_service) as mock:
        mock.entry_by_token = MagicMock(return_value=MagicMock())
        mock.register_key = AsyncMock(return_value=["ssh-ed25519 A", "ecdsa-sha2-nistp256 B"])
        resp = client.post("/api/pc-backups/register-key", json={"token": "tok", "public_key": PC_KEY})
    assert resp.text == "ssh-ed25519 A\necdsa-sha2-nistp256 B\n"


async def test_partial_backup_is_a_restore_point_with_a_warning(db_session):
    snapshot = AsyncMock()
    entry = _entry(db_session)
    with patch(RUN_ZFS, new_callable=AsyncMock, return_value=("", "", 0)), \
         patch("nazman.services.pc_backup_service.notification_store") as store:
        await _service(snapshot=snapshot).record_heartbeat(
            db_session, entry, status="partial", error="some files could not be copied")
    snapshot.create_snapshot.assert_awaited_once()
    assert entry.last_success_at is not None
    assert store.add.call_args.kwargs["level"] == "warning"


def test_overdue_counts_from_the_last_good_backup():
    now = datetime.utcnow()
    entry = PcBackupEntry(created_at=now - timedelta(days=30), last_success_at=now - timedelta(days=8),
                          last_seen_at=now, last_status="error")
    assert entry.days_overdue(7) == 8
    assert entry.days_overdue(9) is None
    assert entry.days_overdue(0) is None
    entry.last_success_at = None
    assert entry.days_overdue(7) == 30
    entry.last_status = "success"  # a row from before last_success_at existed
    assert entry.days_overdue(7) is None


# ── Linux: the script itself, against a stand-in for ssh ─────────────────


@pytest.fixture
def linux_pc(db_session, tmp_path):
    if not all(shutil.which(tool) for tool in ("rrsync", "rsync", "ssh-keygen", "flock")):
        pytest.skip("needs rsync, rrsync, ssh-keygen and flock")
    home, nas, stubs = tmp_path / "home", tmp_path / "nas", tmp_path / "bin"
    for folder in (home / "Documents", home / "Pictures", nas, stubs):
        folder.mkdir(parents=True)
    (home / "Documents" / "a file.txt").write_text("hello")
    (home / "Pictures" / "p.jpg").write_text("pic")
    for name, body in {
        "ssh": f'shift 3; export SSH_ORIGINAL_COMMAND="$*"; exec rrsync -munge -no-lock {nas}',
        "curl": f'cat >> {tmp_path}/posts; echo >> {tmp_path}/posts; echo "ssh-ed25519 HOST"',
        "systemctl": "exit 0",
        "notify-send": "exit 0",
        "zenity": f'[ "$1" = --list ] && cat {tmp_path}/choice; [ "$1" != --question ]',
    }.items():
        (stubs / name).write_text(f"#!/bin/bash\n{body}\n")
        (stubs / name).chmod(0o755)
    script = tmp_path / "download.sh"
    script.write_text(_service().render_script(
        _entry(db_session), nas_host="nas", server_url="http://nas:8080"))
    env = {"HOME": str(home), "PATH": f"{stubs}:{os.environ['PATH']}", "DISPLAY": ":0", "LANG": "C.UTF-8"}

    class Pc:
        def choose(self, *folders):
            (tmp_path / "choice").write_text("\n".join(folders) + "\n")

        def run(self, *args, path=None):
            path = path or home / ".local/bin/nazman-backup"
            return subprocess.run(["bash", str(path), *args], env=env, capture_output=True,
                                  text=True, timeout=60, stdin=subprocess.DEVNULL)

        def posts(self):
            return [json.loads(line) for line in (tmp_path / "posts").read_text().splitlines()]

    pc = Pc()
    pc.home, pc.nas, pc.download = home, nas, script
    return pc


def test_linux_script_sets_up_backs_up_and_changes_folders(linux_pc):
    linux_pc.choose("~/Documents")
    result = linux_pc.run(path=linux_pc.download)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (linux_pc.nas / "home/Documents/a file.txt").read_text() == "hello"
    assert not (linux_pc.nas / "home/Pictures").exists()
    register, beat = linux_pc.posts()
    assert pc_ssh.parse_public_key(register["public_key"])
    assert beat["status"] == "success" and beat["bytes"] == 5

    linux_pc.choose("~/Documents", "~/Pictures")
    assert linux_pc.run("--choose").returncode == 0
    assert linux_pc.run().returncode == 0
    assert (linux_pc.nas / "home/Pictures/p.jpg").exists()


def test_linux_script_refresh_lists_and_measures_the_folders_again(linux_pc, tmp_path):
    linux_pc.choose("~/Documents")
    linux_pc.run(path=linux_pc.download)
    (linux_pc.home / "Documents/big").write_bytes(b"x" * 3 * 1024 * 1024)
    (tmp_path / "bin/zenity").write_text(f"""#!/bin/bash
[ "$1" = --question ] && exit 1
[ "$1" = --list ] || exit 0
printf '%s|' "$@" >> {tmp_path}/lists; echo >> {tmp_path}/lists
if [ ! -e {tmp_path}/refreshed ]; then
    touch {tmp_path}/refreshed; rm {linux_pc.home}/Documents/big; rm -r {linux_pc.home}/Pictures
    echo Refresh; exit 1
fi
cat {tmp_path}/choice
""")
    assert linux_pc.run("--choose").returncode == 0
    _, first, second = (tmp_path / "lists").read_text().split("--list|")
    assert "|TRUE|~/Documents|3." in first and "~/Pictures" in first
    assert "|TRUE|~/Documents|" in second and "~/Documents|3." not in second
    assert "~/Pictures" not in second


def test_linux_script_marks_mounted_folders_and_leaves_them_unticked(linux_pc, tmp_path):
    home = linux_pc.home
    for folder in ("my share", "Documents/deep/disk", "Documents/.hidden"):
        (home / folder).mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (home / "Linked").symlink_to(tmp_path / "elsewhere")
    mounts = ["/", f"{home}/my\\x20share", f"{home}/Documents/deep/disk",
              f"{home}/Documents/.hidden", str(tmp_path / "elsewhere")]
    (tmp_path / "bin/findmnt").write_text(
        "#!/bin/bash\ncat <<'EOF'\n" + "\n".join(mounts) + "\nEOF\n")
    (tmp_path / "bin/findmnt").chmod(0o755)
    (tmp_path / "bin/zenity").write_text(f"""#!/bin/bash
[ "$1" = --question ] && exit 1
[ "$1" = --list ] || exit 0
printf '%s|' "$@" > {tmp_path}/list
cat {tmp_path}/choice
""")
    linux_pc.choose("~", "~/Documents", "~/my share")
    linux_pc.run("--choose", path=linux_pc.download)
    shown = (tmp_path / "list").read_text()
    for name in ("~/my share", "~/Documents/deep/disk", "~/Linked"):
        assert f"|FALSE|{name}|[mounted]|" in shown
    assert "|TRUE|~/Documents|" in shown and "~/Documents|[mounted]" not in shown
    assert ".hidden" not in shown
    saved = (home / ".config/nazman-backup/folders").read_text().splitlines()
    assert saved == ["~", "~/my share"]


def test_linux_script_restores_into_an_empty_folder_only(linux_pc, tmp_path):
    (linux_pc.home / "Documents/link").symlink_to("/etc/hostname")
    linux_pc.choose("~/Documents")
    linux_pc.run(path=linux_pc.download)
    out = tmp_path / "restored"
    assert linux_pc.run("--restore", str(out)).returncode == 0
    assert (out / "home/Documents/a file.txt").read_text() == "hello"
    assert os.readlink(out / "home/Documents/link") == "/etc/hostname"
    assert linux_pc.run("--restore", str(out)).returncode == 1


def test_linux_script_missing_folder_is_a_warning(linux_pc):
    linux_pc.choose("~/Documents", "~/Pictures")
    linux_pc.run(path=linux_pc.download)
    shutil.rmtree(linux_pc.home / "Pictures")
    assert linux_pc.run().returncode == 0
    beat = linux_pc.posts()[-1]
    assert beat["status"] == "partial" and "~/Pictures" in beat["error"]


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