"""PC backup entries: per-(user, PC) datasets, NFS exports, client script,
heartbeat snapshots and retention.

A PC backup entry pairs a user with a machine. NAZMan provisions one ZFS
dataset (``<parent>/<user>/<pc>``) with its own NFS export, hands the PC user
a generated rsync script, and takes an ``auto-*`` snapshot each time the
script reports a successful run (snapshot-on-finish). The parent dataset is
meant to be covered by a NAS backup group for off-disk protection; the entry
list shows which groups cover it.

This is a service because it spans several managers: ZfsManager creates the
datasets, NfsManager owns the export (``sharenfs`` + anon provisioning), and
SnapshotManager takes the restore points. ZFS stays the source of truth for
datasets, snapshots and exports; only the entry metadata and heartbeat state
live in SQLite.
"""

import contextlib
import logging
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from ..managers.nfs_manager import NfsManager
from ..managers.snapshot_manager import SnapshotManager
from ..managers.zfs_manager import ZfsManager
from ..models.backup_zfs import BackupGroup, BackupGroupDataset
from ..models.pc_backup import PcBackupEntry
from ..utils.commands import run_zfs
from ..utils.exceptions import DatasetError, NotFoundError, ValidationError
from ..utils.validation import validate_dataset_component, validate_dataset_name

logger = logging.getLogger(__name__)

DEFAULT_RETENTION = 72
_NAME_MAX = 100
_RETENTION_MAX = 1000

# The client script is generated per entry. @@PLACEHOLDER@@ markers are
# substituted by render_script(); everything else (including bash $vars and
# the quoted heredocs) is shipped verbatim.
_SCRIPT_TEMPLATE = r'''#!/usr/bin/env bash
#
# NAZMan PC backup — @@NAME@@
#
# Copies your folders to a private backup folder on the NAS over NFS using
# rsync, then reports the result to NAZMan so your administrator can see
# when you last backed up.
#
# This file was generated for you by NAZMan. To change what is backed up or
# how often, edit your settings file (created on first run):
#
#     ~/.config/nazman-backup.conf
#
# Usage:
#   nazman-backup.sh                   run one backup now
#   nazman-backup.sh --status          show your last backup information
#   nazman-backup.sh --install-timer   back up automatically every day
#   nazman-backup.sh --uninstall-timer stop the automatic backups

set -uo pipefail

# -- Generated values (tied to your NAZMan entry; do not edit) -------------
ENTRY_NAME="@@NAME@@"
NAS_HOST="@@NAS_HOST@@"
EXPORT_PATH="/@@DATASET@@"
TOKEN="@@TOKEN@@"
SERVER_URL="@@SERVER_URL@@"
MOUNT_POINT="/mnt/@@DATASET@@"
TIMER_SERVICE="nazman-backup-@@SLUG@@.service"
TIMER_UNIT="nazman-backup-@@SLUG@@.timer"

CONF="$HOME/.config/nazman-backup.conf"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/nazman-backup"
LOG_FILE="$STATE_DIR/backup.log"
LOCK_FILE="$STATE_DIR/backup.lock"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
SCRIPT_PATH="$(readlink -f "$0" 2>/dev/null || echo "$0")"

# -- Settings (defaults; your conf file overrides these) -------------------
SOURCES=("$HOME")
EXCLUDES=("Trash" ".cache" ".thumbnails")
MIRROR=0
TIMER_TIME="02:30"

write_default_conf() {
    if [[ -f "$CONF" ]]; then
        return 0
    fi
    mkdir -p "$(dirname "$CONF")"
    cat > "$CONF" <<'NAZMAN_BACKUP_CONF'
# NAZMan PC backup settings -- edit this file, save, then run the script
# again. Changes here apply to every run (manual and automatic).

# Folders to back up. Each one appears in your backup under its own name.
# Example: SOURCES=("$HOME/Documents" "$HOME/Pictures")
SOURCES=("$HOME")

# Folder names to skip, at any depth (trash, caches, thumbnails, ...).
EXCLUDES=("Trash" ".cache" ".thumbnails")

# 1 = also remove from the backup any file you delete here (mirror mode).
# Use with care: the server keeps snapshots, but mirror mode makes the
# backup follow deletions immediately.
MIRROR=0

# Time of day (24h, HH:MM) for the automatic daily backup, used by
# --install-timer.
TIMER_TIME="02:30"

# Uncomment to override the generated server details, e.g. after the
# network or NAZMan address changes:
# NAS_HOST="192.168.1.10"
# SERVER_URL="http://192.168.1.10:8080"
NAZMAN_BACKUP_CONF
    echo "Created settings file: $CONF"
    echo "Edit it to choose which folders to back up."
}

load_conf() {
    if [[ -f "$CONF" ]]; then
        source "$CONF"
    fi
}

usage() {
    cat <<EOF
Usage: $SCRIPT_PATH [command]

Commands:
  (none)                 run one backup now
  --status               show when you last backed up and what happened
  --install-timer        back up automatically every day
  --uninstall-timer      remove the automatic backup

Settings: $CONF
Log:      $LOG_FILE
NAZMan:   $SERVER_URL
EOF
}

preflight() {
    local missing=0 bin
    for bin in rsync curl flock mountpoint; do
        if ! command -v "$bin" >/dev/null 2>&1; then
            echo "Missing required command: $bin"
            missing=1
        fi
    done
    if ! command -v mount.nfs >/dev/null 2>&1; then
        echo "The NFS client (mount.nfs) is not installed."
        missing=1
    fi
    if [[ $missing -ne 0 ]]; then
        echo
        echo "Install the missing pieces with:"
        echo "    sudo apt install -y rsync curl nfs-common util-linux"
        return 1
    fi
    return 0
}

ensure_mount() {
    if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
        return 0
    fi

    # An fstab entry with x-systemd.automount mounts on first use; trigger it
    # instead of fighting it with a manual mount.
    local escaped="${MOUNT_POINT#/}"
    escaped="${escaped//\//-}"
    if systemctl list-unit-files --type=automount 2>/dev/null | grep -q "^${escaped}\.automount"; then
        echo "Waiting for the automatic mount at $MOUNT_POINT ..."
        timeout 45 ls "$MOUNT_POINT" >/dev/null 2>&1 || true
        if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
            return 0
        fi
    fi

    echo "Mounting $NAS_HOST:$EXPORT_PATH at $MOUNT_POINT (sudo) ..."
    sudo mkdir -p "$MOUNT_POINT" || return 1
    if sudo mount -t nfs -o soft "$NAS_HOST:$EXPORT_PATH" "$MOUNT_POINT"; then
        return 0
    fi

    echo
    echo "Could not mount the backup share."
    echo "For a boot-safe setup that never blocks your login, add this line to"
    echo "/etc/fstab (edit with: sudo nano /etc/fstab), then run:"
    echo "    sudo systemctl daemon-reload"
    echo
    echo "$NAS_HOST:$EXPORT_PATH $MOUNT_POINT nfs _netdev,x-systemd.automount,noauto 0 0"
    echo
    return 1
}

report_heartbeat() {  # $1=status  $2=bytes (optional)  $3=error (optional)
    local payload="{\"token\": \"$TOKEN\", \"status\": \"$1\""
    if [[ -n "${2:-}" ]]; then
        payload+=", \"bytes\": $2"
    fi
    if [[ -n "${3:-}" ]]; then
        local safe_err="${3//\\/}"
        safe_err="${safe_err//\"/}"
        safe_err="${safe_err//$'\n'/ }"
        payload+=", \"error\": \"$safe_err\""
    fi
    payload+="}"
    if ! curl -fsS -m 20 -X POST "$SERVER_URL/api/pc-backups/heartbeat" \
            -H 'Content-Type: application/json' \
            -d "$payload" >/dev/null 2>&1; then
        echo "Note: could not report to NAZMan at $SERVER_URL (your backup is unaffected)."
    fi
}

log_line() {
    mkdir -p "$STATE_DIR"
    if [[ -f "$LOG_FILE" ]]; then
        local size
        size="$(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0)"
        if [[ "$size" -gt 1048576 ]]; then
            tail -n 500 "$LOG_FILE" > "$LOG_FILE.tmp" && mv "$LOG_FILE.tmp" "$LOG_FILE"
        fi
    fi
    printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >> "$LOG_FILE"
}

run_backup() {
    if ! preflight; then
        return 1
    fi
    write_default_conf
    load_conf

    mkdir -p "$STATE_DIR"

    if ! ensure_mount; then
        log_line "FAILED: could not mount $NAS_HOST:$EXPORT_PATH"
        report_heartbeat error "" "could not mount $NAS_HOST:$EXPORT_PATH"
        return 1
    fi

    local rsync_args=(-a --partial --info=progress2) exclude
    for exclude in "${EXCLUDES[@]}"; do
        rsync_args+=(--exclude="$exclude")
    done
    if [[ "$MIRROR" == "1" ]]; then
        echo "MIRROR mode is on: files you delete here will also be deleted on the NAS."
        rsync_args+=(--delete)
    fi

    local src base status=success error=""
    for src in "${SOURCES[@]}"; do
        src="${src%/}"
        if [[ ! -d "$src" ]]; then
            echo "Skipping missing folder: $src"
            continue
        fi
        base="$(basename "$src")"
        echo "== Backing up $src/ to your NAS backup folder ($base/) =="
        if ! rsync "${rsync_args[@]}" "$src/" "$MOUNT_POINT/$base/"; then
            status=error
            error="rsync failed for $src"
            log_line "FAILED: rsync exited non-zero for $src"
        fi
    done

    if [[ "$status" == "success" ]]; then
        local total bytes
        total="$(du -sh "$MOUNT_POINT" 2>/dev/null | cut -f1)"
        bytes="$(du -sb "$MOUNT_POINT" 2>/dev/null | cut -f1)"
        log_line "OK: backup complete${total:+ ($total on the NAS)}"
        echo "Backup complete. Your files are on the NAS${total:+ ($total)}."
        report_heartbeat success "${bytes:-}" ""
    else
        echo "Backup finished with errors: $error"
        report_heartbeat error "" "$error"
        return 1
    fi
}

show_status() {
    echo "NAZMan PC backup: $ENTRY_NAME"
    echo "  server:   $SERVER_URL"
    echo "  share:    $NAS_HOST:$EXPORT_PATH"
    if [[ -f "$LOG_FILE" ]]; then
        echo "  recent activity:"
        tail -n 5 "$LOG_FILE" | sed 's/^/    /'
    else
        echo "  no runs logged yet"
    fi
    if systemctl --user cat "$TIMER_UNIT" >/dev/null 2>&1; then
        echo "  schedule:"
        systemctl --user list-timers --no-pager "$TIMER_UNIT" 2>/dev/null | sed -n '2p' | sed 's/^/    /'
    else
        echo "  schedule: automatic backup not installed (run: $SCRIPT_PATH --install-timer)"
    fi
    echo "  settings: $CONF"
    echo "  log:      $LOG_FILE"
}

install_timer() {
    write_default_conf
    load_conf

    if ! [[ "$TIMER_TIME" =~ ^[0-9]{1,2}:[0-9]{2}$ ]]; then
        echo "TIMER_TIME in $CONF must be HH:MM (24 hour clock); got: $TIMER_TIME"
        return 1
    fi

    mkdir -p "$SYSTEMD_USER_DIR" "$STATE_DIR"

    cat > "$SYSTEMD_USER_DIR/$TIMER_SERVICE" <<EOF
[Unit]
Description=NAZMan PC backup ($ENTRY_NAME)

[Service]
Type=oneshot
ExecStart=/bin/bash
Arguments=$SCRIPT_PATH
EOF

    cat > "$SYSTEMD_USER_DIR/$TIMER_UNIT" <<EOF
[Unit]
Description=Daily NAZMan PC backup ($ENTRY_NAME)

[Timer]
OnCalendar=*-*-* $TIMER_TIME:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

    systemctl --user daemon-reload
    systemctl --user enable --now "$TIMER_UNIT"

    if ! loginctl show-user "${USER:-$(id -un)}" 2>/dev/null | grep -q "Linger=yes"; then
        echo "Enabling linger so backups run while you are not logged in ..."
        loginctl enable-linger "${USER:-$(id -un)}" 2>/dev/null \
            || sudo loginctl enable-linger "${USER:-$(id -un)}" 2>/dev/null \
            || echo "Note: could not enable linger automatically. Run: sudo loginctl enable-linger $(id -un)"
    fi

    echo "Automatic daily backup installed (every day at $TIMER_TIME)."
    if ! grep -qsF "$MOUNT_POINT" /etc/fstab; then
        echo
        echo "Note: for unattended backups the share must mount at boot. Add this line"
        echo "to /etc/fstab (edit with: sudo nano /etc/fstab), then run:"
        echo "    sudo systemctl daemon-reload"
        echo
        echo "$NAS_HOST:$EXPORT_PATH $MOUNT_POINT nfs _netdev,x-systemd.automount,noauto 0 0"
        echo
    fi
}

uninstall_timer() {
    systemctl --user disable --now "$TIMER_UNIT" 2>/dev/null || true
    rm -f "$SYSTEMD_USER_DIR/$TIMER_SERVICE" "$SYSTEMD_USER_DIR/$TIMER_UNIT"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "Automatic backup removed. Your existing backups on the NAS are untouched."
}

main() {
    mkdir -p "$STATE_DIR"
    exec 9>"$LOCK_FILE"
    if ! flock -n 9; then
        echo "Another backup run is already in progress; exiting."
        exit 0
    fi

    case "${1:-run}" in
        run)                run_backup ;;
        --status)           show_status ;;
        --install-timer)    install_timer ;;
        --uninstall-timer)  uninstall_timer ;;
        -h|--help)          usage ;;
        *)                  echo "Unknown option: $1"; echo; usage; exit 1 ;;
    esac
}

main "$@"
'''


class PcBackupService:
    """Provisions and monitors per-(user, PC) backup entries."""

    def __init__(
        self,
        zfs: ZfsManager,
        nfs: NfsManager,
        snapshot: SnapshotManager,
    ):
        self._zfs = zfs
        self._nfs = nfs
        self._snapshot = snapshot

    # ── Entries ──────────────────────────────────────────────────────────

    def list_entries(self, db: Session) -> List[PcBackupEntry]:
        return db.query(PcBackupEntry).order_by(PcBackupEntry.name).all()

    def get_entry(self, db: Session, entry_id: int) -> PcBackupEntry:
        entry = db.get(PcBackupEntry, entry_id)
        if entry is None:
            raise NotFoundError(f"PC backup entry {entry_id} not found")
        return entry

    def entry_by_token(self, db: Session, token: str) -> Optional[PcBackupEntry]:
        if not token:
            return None
        return db.query(PcBackupEntry).filter(PcBackupEntry.token == token).first()

    async def create_entry(
        self,
        db: Session,
        *,
        name: str,
        username: str,
        pc_label: str,
        parent_dataset: str,
        snapshot_on_finish: bool = True,
        retention: int = DEFAULT_RETENTION,
        client_spec: str = "*",
    ) -> PcBackupEntry:
        name = (name or "").strip()
        if not name:
            raise ValidationError("Name is required")
        if len(name) > _NAME_MAX:
            raise ValidationError(f"Name must be {_NAME_MAX} characters or fewer")
        if db.query(PcBackupEntry).filter(PcBackupEntry.name == name).first():
            raise ValidationError(f"A PC backup entry named '{name}' already exists")

        username = validate_dataset_component(username)
        pc_label = validate_dataset_component(pc_label)
        parent_dataset = validate_dataset_name(parent_dataset)
        if not 1 <= retention <= _RETENTION_MAX:
            raise ValidationError(f"Retention must be between 1 and {_RETENTION_MAX}")

        dataset = f"{parent_dataset}/{username}/{pc_label}"
        validate_dataset_name(dataset)

        pool_name = parent_dataset.split("/", 1)[0]
        parent_rel = parent_dataset.split("/", 1)[1] if "/" in parent_dataset else ""

        if not await self._zfs.dataset_exists(parent_dataset):
            await self._zfs.create_dataset(
                db, parent_rel, pool_name, compression="lz4"
            )

        # An existing child dataset is reused rather than rejected: deleting an
        # entry keeps its data by default, so re-adding the same user/PC must
        # be able to pick it back up.
        created_child = False
        if not await self._zfs.dataset_exists(dataset):
            child_rel = f"{parent_rel}/{username}/{pc_label}" if parent_rel \
                else f"{username}/{pc_label}"
            await self._zfs.create_dataset(
                db, child_rel, pool_name, compression="lz4"
            )
            created_child = True

        try:
            await self._nfs.set_export(
                db, dataset, client_spec=client_spec,
                options={"sync": True, "no_subtree_check": True},
            )
            entry = PcBackupEntry(
                name=name,
                username=username,
                pc_label=pc_label,
                dataset=dataset,
                parent_dataset=parent_dataset,
                client_spec=client_spec,
                token=secrets.token_urlsafe(32),
                snapshot_on_finish=snapshot_on_finish,
                retention=retention,
            )
            db.add(entry)
            db.commit()
            db.refresh(entry)
            return entry
        except Exception:
            if created_child:
                with contextlib.suppress(Exception):
                    await run_zfs(
                        "destroy", "-R", dataset, timeout=120, check=False
                    )
            db.rollback()
            raise

    async def update_entry(
        self,
        db: Session,
        entry_id: int,
        *,
        name: Optional[str] = None,
        snapshot_on_finish: Optional[bool] = None,
        retention: Optional[int] = None,
    ) -> PcBackupEntry:
        entry = self.get_entry(db, entry_id)
        if name is not None:
            name = name.strip()
            if not name:
                raise ValidationError("Name is required")
            if len(name) > _NAME_MAX:
                raise ValidationError(f"Name must be {_NAME_MAX} characters or fewer")
            other = db.query(PcBackupEntry).filter(
                PcBackupEntry.name == name, PcBackupEntry.id != entry.id,
            ).first()
            if other:
                raise ValidationError(f"A PC backup entry named '{name}' already exists")
            entry.name = name
        if snapshot_on_finish is not None:
            entry.snapshot_on_finish = snapshot_on_finish
        if retention is not None:
            if not 1 <= retention <= _RETENTION_MAX:
                raise ValidationError(f"Retention must be between 1 and {_RETENTION_MAX}")
            entry.retention = retention
        db.commit()
        return entry

    async def delete_entry(
        self, db: Session, entry_id: int, *, destroy_dataset: bool = False
    ) -> Dict[str, Any]:
        entry = self.get_entry(db, entry_id)
        dataset = entry.dataset

        if destroy_dataset:
            _, stderr, returncode = await run_zfs(
                "destroy", "-R", dataset, timeout=300, check=False
            )
            if returncode != 0:
                raise DatasetError(
                    f"Failed to destroy dataset '{dataset}': {stderr.strip()}"
                )

        with contextlib.suppress(Exception):
            await self._nfs.delete_export(db, dataset)

        db.delete(entry)
        db.commit()
        return {"deleted": entry_id, "dataset_destroyed": destroy_dataset}

    # ── Heartbeat ────────────────────────────────────────────────────────

    async def record_heartbeat(
        self,
        db: Session,
        entry: PcBackupEntry,
        *,
        status: str,
        bytes_transferred: Optional[int] = None,
        error: Optional[str] = None,
    ) -> PcBackupEntry:
        entry.last_seen_at = datetime.now(timezone.utc)
        entry.last_bytes = bytes_transferred
        entry.last_status = status
        entry.last_error = (error or None)
        db.commit()

        # Snapshot-on-finish is best effort: a failure is recorded on the
        # entry but never fails the backup report.
        if status == "success" and entry.snapshot_on_finish:
            try:
                await self.snapshot_entry(db, entry)
            except Exception as exc:
                logger.exception(
                    "snapshot after PC backup heartbeat failed for '%s'", entry.name
                )
                entry.last_error = f"snapshot failed: {exc}"
                db.commit()
        return entry

    async def snapshot_entry(self, db: Session, entry: PcBackupEntry) -> None:
        snap_name = f"auto-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
        await self._snapshot.create_snapshot(db, entry.dataset, snap_name)
        await self._apply_retention(entry.dataset, entry.retention)

    async def _apply_retention(self, dataset_name: str, retention: int) -> None:
        """Keep only the newest N ``auto-*`` snapshots.

        Mirrors the scheduler's retention semantics: user snapshots and
        ``backup-*`` NAS-backup anchors are never touched.
        """
        stdout, _, returncode = await run_zfs(
            "list", "-H", "-o", "name", "-t", "snapshot", dataset_name, op="read",
        )
        if returncode != 0:
            return
        autos = sorted(
            (s for s in stdout.strip().split("\n") if s and "@auto-" in s),
            reverse=True,
        )
        for snap in autos[retention:]:
            await run_zfs("destroy", snap, timeout=60, check=False)

    # ── Script + coverage ────────────────────────────────────────────────

    def render_script(
        self, entry: PcBackupEntry, *, nas_host: str, server_url: str
    ) -> str:
        slug = entry.dataset.replace("/", "-")
        replacements = {
            "@@NAME@@": entry.name,
            "@@DATASET@@": entry.dataset,
            "@@SLUG@@": slug,
            "@@NAS_HOST@@": nas_host,
            "@@SERVER_URL@@": server_url,
            "@@TOKEN@@": entry.token,
        }
        script = _SCRIPT_TEMPLATE
        for marker, value in replacements.items():
            script = script.replace(marker, value)
        return script

    def nas_backup_groups(self, db: Session, dataset_name: str) -> List[str]:
        """Names of backup groups whose dataset list covers this dataset.

        Backups are recursive (``zfs send -R``), so a group covering any
        ancestor of the dataset covers it too.
        """
        rows = (
            db.query(BackupGroup.name, BackupGroupDataset.dataset_name)
            .join(BackupGroupDataset, BackupGroupDataset.group_id == BackupGroup.id)
            .all()
        )
        covered = {
            group_name
            for group_name, group_dataset in rows
            if dataset_name == group_dataset
            or dataset_name.startswith(f"{group_dataset}/")
        }
        return sorted(covered)

    def describe(self, db: Session, entry: PcBackupEntry) -> Dict[str, Any]:
        return {
            "id": entry.id,
            "name": entry.name,
            "username": entry.username,
            "pc_label": entry.pc_label,
            "dataset": entry.dataset,
            "parent_dataset": entry.parent_dataset,
            "client_spec": entry.client_spec,
            "snapshot_on_finish": entry.snapshot_on_finish,
            "retention": entry.retention,
            "created_at": entry.created_at,
            "updated_at": entry.updated_at,
            "last_seen_at": entry.last_seen_at,
            "last_bytes": entry.last_bytes,
            "last_status": entry.last_status,
            "last_error": entry.last_error,
            "nas_backup_groups": self.nas_backup_groups(db, entry.dataset),
        }