"""PC backup entries: per-(user, PC) datasets, network shares, client
scripts, heartbeat snapshots and retention.

A PC backup entry pairs a user with a machine. NAZMan provisions one ZFS
dataset (``<parent>/<user>/<pc>``) with its own share, hands the PC user a
generated backup script, and takes an ``auto-*`` snapshot each time the
script reports a successful run (snapshot-on-finish). Linux entries get an
NFS export and an rsync script; Windows entries get an SMB share restricted
to a per-entry Samba account and a PowerShell/robocopy script. The parent
dataset is meant to be covered by a NAS backup group for off-disk protection;
the entry list shows which groups cover it.

This is a service because it spans several managers: ZfsManager creates the
datasets, NfsManager owns the NFS export and SmbManager the SMB share and
per-entry account, and SnapshotManager takes the restore points. ZFS stays
the source of truth for datasets, snapshots and exports; only the entry
metadata, share credentials and heartbeat state live in SQLite.
"""

import contextlib
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from ..managers.nfs_manager import NfsManager
from ..managers.smb_manager import SmbManager
from ..managers.snapshot_manager import SnapshotManager
from ..managers.zfs_manager import ZfsManager
from ..models.backup_zfs import BackupGroup, BackupGroupDataset
from ..models.pc_backup import PcBackupEntry
from ..utils.commands import run_zfs
from ..utils.exceptions import DatasetError, NotFoundError, SmbError, ValidationError
from ..utils.notification_store import notification_store
from ..utils.validation import validate_dataset_component, validate_dataset_name

logger = logging.getLogger(__name__)

DEFAULT_RETENTION = 72
_NAME_MAX = 100
_RETENTION_MAX = 1000
_PLATFORMS = ("linux", "windows")


def _human_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024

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

# Windows 11 client: PowerShell + robocopy over SMB. Same @@PLACEHOLDER@@
# contract as the bash template, plus the per-entry Samba credentials.
_WINDOWS_SCRIPT_TEMPLATE = r'''#
# NAZMan PC backup — @@NAME@@
#
# Copies your folders to a private backup folder on the NAS over SMB using
# robocopy, then reports the result to NAZMan so your administrator can see
# when you last backed up.
#
# This file was generated for you by NAZMan for Windows 11. To change what
# is backed up or how often, edit your settings file (created on first run):
#
#     %USERPROFILE%\.config\nazman-backup.conf
#
# Usage (from PowerShell):
#   powershell -NoProfile -ExecutionPolicy Bypass -File nazman-backup.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File nazman-backup.ps1 --status
#   powershell -NoProfile -ExecutionPolicy Bypass -File nazman-backup.ps1 --install-scheduler
#   powershell -NoProfile -ExecutionPolicy Bypass -File nazman-backup.ps1 --uninstall-scheduler
#   powershell -NoProfile -ExecutionPolicy Bypass -File nazman-backup.ps1 --install-shortcut
#   powershell -NoProfile -ExecutionPolicy Bypass -File nazman-backup.ps1 --remove-shortcut

$ErrorActionPreference = 'Stop'

# -- Generated values (tied to your NAZMan entry; do not edit) -------------
$EntryName   = '@@NAME@@'
$NasHost     = '@@NAS_HOST@@'
$Dataset     = '@@DATASET@@'
$ShareName   = '@@SMB_SHARE@@'
$SmbUser     = '@@SMB_USER@@'
$SmbPassword = '@@SMB_PASSWORD@@'
$Token       = '@@TOKEN@@'
$ServerUrl   = '@@SERVER_URL@@'
$TaskName    = 'nazman-backup-@@SLUG@@'

$ConfPath   = Join-Path $env:USERPROFILE '.config\nazman-backup.conf'
$StateDir   = Join-Path $env:LOCALAPPDATA 'nazman-backup'
$LogFile    = Join-Path $StateDir 'backup.log'
$ConfHashFile = Join-Path $StateDir 'settings.sha256'
$ScriptPath = $MyInvocation.MyCommand.Path
$RemotePath = "\\$NasHost\$ShareName"

# -- Settings (defaults; your conf file overrides these) -------------------
$SOURCES = @(
    (Join-Path $env:USERPROFILE 'Desktop'),
    (Join-Path $env:USERPROFILE 'Documents'),
    (Join-Path $env:USERPROFILE 'Downloads'),
    (Join-Path $env:USERPROFILE 'Pictures'),
    (Join-Path $env:USERPROFILE 'Music'),
    (Join-Path $env:USERPROFILE 'Videos')
)
$EXCLUDES = @('AppData')
$MIRROR = 0
$TIMER_TIME = '02:30'

function Write-DefaultConf {
    if (Test-Path -LiteralPath $ConfPath) { return }
    New-Item -ItemType Directory -Force -Path (Split-Path $ConfPath) | Out-Null
    $conf = @'
# NAZMan PC backup settings -- edit this file, save, then run the script
# again. Changes here apply to every run (manual and automatic).
#
# This file is PowerShell: folder lists use @(...), one quoted path per
# line, commas between lines.

# Folders to back up. Each one appears in your backup under its own name.
# Tip: if you use OneDrive it may hold your Documents etc. instead -- add
# its folder too, e.g. "$env:USERPROFILE\OneDrive".
$SOURCES = @(
    "$env:USERPROFILE\Desktop",
    "$env:USERPROFILE\Documents",
    "$env:USERPROFILE\Downloads",
    "$env:USERPROFILE\Pictures",
    "$env:USERPROFILE\Music",
    "$env:USERPROFILE\Videos"
)

# Folder names to skip, at any depth (caches, app junk, ...).
$EXCLUDES = @('AppData')

# 1 = also remove from the backup any file you delete here (mirror mode).
# Use with care: the server keeps snapshots, but mirror mode makes the
# backup follow deletions immediately.
$MIRROR = 0

# Time of day (24h, HH:MM) for the automatic daily backup, used by
# --install-scheduler.
$TIMER_TIME = '02:30'
'@
    Set-Content -LiteralPath $ConfPath -Value $conf -Encoding UTF8
    Write-Host "Created settings file: $ConfPath"
    Write-Host "Edit it to choose which folders to back up."
}

function Show-Usage {
    @"
Usage: $ScriptPath [command]

Commands:
  (none)                 run one backup now
  --status               show when you last backed up and what happened
  --install-scheduler    back up automatically every day (also adds the
                         Start menu shortcut)
  --uninstall-scheduler  remove the automatic backup (keeps the shortcut)
  --install-shortcut     add a "back up now" Start menu entry
  --remove-shortcut      remove the "back up now" Start menu entry

Settings: $ConfPath
Log:      $LogFile
NAZMan:   $ServerUrl
"@ | Write-Host
}

function Write-LogLine([string]$Message) {
    if (-not (Test-Path -LiteralPath $StateDir)) {
        New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    }
    if (Test-Path -LiteralPath $LogFile) {
        if ((Get-Item -LiteralPath $LogFile).Length -gt 1MB) {
            Set-Content -LiteralPath $LogFile -Encoding UTF8 `
                -Value (Get-Content -LiteralPath $LogFile -Tail 500)
        }
    }
    $line = '{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8
}

# Run messages on the console carry a wall-clock stamp, like the log file,
# so output from different runs can be told apart at a glance.
function Write-Stamped([string]$Message) {
    Write-Host ('[{0}] {1}' -f (Get-Date -Format 'HH:mm:ss'), $Message)
}

function Report-Heartbeat([string]$Status, $Bytes, $ChangedBytes, [string]$ErrMsg) {
    $payload = @{ token = $Token; status = $Status }
    if ($null -ne $Bytes) { $payload['bytes'] = [long]$Bytes }
    if ($null -ne $ChangedBytes) { $payload['changed_bytes'] = [long]$ChangedBytes }
    if ($ErrMsg) { $payload['error'] = $ErrMsg }
    try {
        Invoke-RestMethod -Method Post -TimeoutSec 20 `
            -Uri "$ServerUrl/api/pc-backups/heartbeat" `
            -ContentType 'application/json' `
            -Body ($payload | ConvertTo-Json -Compress) | Out-Null
    } catch {
        Write-Stamped "Note: could not report to NAZMan at $ServerUrl (your backup is unaffected)."
    }
}

# Best-effort desktop toast (Windows 10/11). Toasts only render in an
# interactive session: a signed-out scheduled run, or a machine with
# notifications switched off, simply gets no popup -- the backup, the
# console output and the log are unaffected.
function Show-Toast([string]$Title, [string]$Body) {
    try {
        # Safety net: Windows itself clips long toast text, so every call
        # site keeps bodies short; if one ever slips through, cut on a word
        # boundary rather than mid-word.
        if ($Body.Length -gt 160) {
            $cut = $Body.Substring(0, 157).LastIndexOf(' ')
            if ($cut -lt 100) { $cut = 157 }
            $Body = $Body.Substring(0, $cut) + '...'
        }
        [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
        [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
        [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] | Out-Null
        $xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
            [Windows.UI.Notifications.ToastTemplateType]::ToastText02)
        $texts = $xml.GetElementsByTagName('text')
        $texts.Item(0).AppendChild($xml.CreateTextNode($Title)) | Out-Null
        $texts.Item(1).AppendChild($xml.CreateTextNode($Body)) | Out-Null
        $toast = New-Object -TypeName Windows.UI.Notifications.ToastNotification -ArgumentList $xml
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('NAZMan Backup').Show($toast)
    } catch {
    }
}

function Format-Duration([TimeSpan]$Elapsed) {
    if ($Elapsed.TotalHours -ge 1) { return ('{0:N1} hours' -f $Elapsed.TotalHours) }
    if ($Elapsed.TotalMinutes -ge 1) { return ('{0:N1} min' -f $Elapsed.TotalMinutes) }
    return ('{0} sec' -f [math]::Round($Elapsed.TotalSeconds))
}

# net use reports its errors on stderr, and this script runs with
# $ErrorActionPreference = 'Stop': a 2>&1 redirect turns those stderr lines
# into terminating errors, which aborts the script on the harmless
# "no previous mapping" cleanup before the connection is even attempted.
# Invoke-NetUse runs net use under a local Continue and callers judge it by
# exit code instead.
function Invoke-NetUse {
    param([string[]]$NetArgs)
    $ErrorActionPreference = 'Continue'
    return & net use @NetArgs 2>&1
}

function Connect-Share {
    Invoke-NetUse @($RemotePath, '/delete', '/yes') | Out-Null
    $out = Invoke-NetUse @($RemotePath, $SmbPassword, "/user:$SmbUser", '/persistent:no')
    if ($LASTEXITCODE -ne 0) {
        $detail = ($out -join ' ')
        if ($detail -match '1219|multiple connections') {
            throw "this PC already has a connection to $NasHost under a different user name. Close any open windows or files on the NAS, or run 'net use * /delete' to drop every NAS connection, then run this script again. net use said: $detail"
        }
        throw "could not connect to $RemotePath ($detail)"
    }
}

function Disconnect-Share {
    Invoke-NetUse @($RemotePath, '/delete', '/yes') | Out-Null
}

function Join-SharePath([string]$Name) {
    if ($Name) { return "$RemotePath\$Name" }
    return $RemotePath
}

function Format-Size($Bytes) {
    if ($Bytes -ge 1TB) { return ('{0:N1} TB' -f ($Bytes / 1TB)) }
    if ($Bytes -ge 1GB) { return ('{0:N1} GB' -f ($Bytes / 1GB)) }
    if ($Bytes -ge 1MB) { return ('{0:N1} MB' -f ($Bytes / 1MB)) }
    if ($Bytes -ge 1KB) { return ('{0:N1} KB' -f ($Bytes / 1KB)) }
    return "$Bytes B"
}

# Classify a source folder's storage. UNC paths are network folders; for
# drive-letter paths, ask Windows what kind of drive holds them. Only the
# cases worth warning about return a message.
function Get-SourceWarning([string]$Src) {
    if ($Src.StartsWith('\\')) {
        return "Note: $Src is a network folder -- it will be copied over the network."
    }
    if (-not (Test-Path -LiteralPath $Src)) { return $null }
    try {
        $root = [System.IO.Path]::GetPathRoot($Src)
        $type = (New-Object System.IO.DriveInfo($root)).DriveType
    } catch {
        return $null
    }
    if ($type -eq [System.IO.DriveType]::Removable) {
        return "Note: $Src is on a removable (USB) disk -- it will be backed up whenever the disk is attached."
    }
    if ($type -eq [System.IO.DriveType]::Network) {
        return "Note: $Src is on a mapped network drive -- it will be copied over the network."
    }
    return $null
}

# When the settings file is first seen or has changed since the last run,
# check the folders it lists and warn about anything on a USB disk or a
# network folder. The hash file is what tells "changed" from "unchanged".
function Check-SettingsChanges {
    if (-not (Test-Path -LiteralPath $ConfPath)) { return }
    $hash = (Get-FileHash -LiteralPath $ConfPath -Algorithm SHA256).Hash
    $saved = $null
    if (Test-Path -LiteralPath $ConfHashFile) {
        $saved = Get-Content -LiteralPath $ConfHashFile -ErrorAction SilentlyContinue |
            Select-Object -First 1
    }
    if ($saved -eq $hash) { return }
    foreach ($src in $SOURCES) {
        $warning = Get-SourceWarning $src
        if ($warning) { Write-Stamped $warning }
    }
    if (-not (Test-Path -LiteralPath $StateDir)) {
        New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    }
    Set-Content -LiteralPath $ConfHashFile -Value $hash -Encoding UTF8
}

function Copy-SourceToShare([string]$Src) {
    $base = Split-Path $Src -Leaf
    $dest = Join-SharePath $base
    Write-Stamped "== Backing up $Src\ to your NAS backup folder ($base\) =="
    $rcArgs = @($Src, $dest, '/E', '/XJ', '/R:2', '/W:5', '/NP')
    foreach ($ex in $EXCLUDES) { $rcArgs += @('/XD', $ex) }
    if ($MIRROR -eq 1) {
        Write-Stamped 'MIRROR mode is on: files you delete here will also be deleted on the NAS.'
        $rcArgs += '/MIR'
    }
    # Tee keeps robocopy's output live on the console and collects the lines
    # so the trailing summary can be parsed; Write-Host means nothing leaks
    # into the function's output stream.
    $rcLines = $null
    & robocopy @rcArgs | Tee-Object -Variable rcLines | ForEach-Object { Write-Host $_ }
    $code = $LASTEXITCODE
    # robocopy exit codes 0-7 are success variants; 8 and above are errors.
    if ($code -ge 8) {
        throw "robocopy failed for $Src (exit code $code)"
    }
    # The summary's "Bytes" row lists Total, Copied, Skipped, Mismatch,
    # FAILED, Extras -- the second number is what this run copied. A localised
    # Windows may not label the row "Bytes"; $null then means "unknown".
    foreach ($line in $rcLines) {
        if ($line -match '^\s*Bytes\s*:') {
            $nums = @($line -split '\s+' | Where-Object { $_ -match '^\d+$' })
            if ($nums.Count -ge 2) { return [long]$nums[1] }
            return $null
        }
    }
    return $null
}

function Invoke-Backup {
    if (-not (Test-Path -LiteralPath $StateDir)) {
        New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    }

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    Write-Stamped "== NAZMan backup: $EntryName -- started =="
    Show-Toast 'Backup started' "NAZMan backup: $EntryName is copying your files to the NAS."

    try {
        Connect-Share
    } catch {
        $msg = $_.Exception.Message
        Write-Stamped $msg
        Write-LogLine "FAILED: $msg"
        Show-Toast 'Backup failed' "NAZMan backup: $EntryName could not reach the NAS -- see the log for details."
        Report-Heartbeat 'error' $null $null $msg
        return $false
    }

    $failed = $false
    $errMsg = ''
    $changed = 0L
    $changedKnown = $false
    try {
        foreach ($src in $SOURCES) {
            if (-not (Test-Path -LiteralPath $src)) {
                Write-Stamped "Skipping missing folder: $src"
                continue
            }
            try {
                $srcChanged = Copy-SourceToShare $src
                if ($null -ne $srcChanged) {
                    $changed += $srcChanged
                    $changedKnown = $true
                }
            } catch {
                $failed = $true
                $errMsg = $_.Exception.Message
                Write-LogLine "FAILED: $errMsg"
            }
        }
    } finally {
        Disconnect-Share
    }

    if ($failed) {
        Write-Stamped "Backup finished with errors: $errMsg"
        Show-Toast 'Backup failed' "NAZMan backup: $EntryName -- backup had errors; see the log for details."
        Report-Heartbeat 'error' $null $null $errMsg
        return $false
    }

    $bytes = 0L
    foreach ($src in $SOURCES) {
        if (-not (Test-Path -LiteralPath $src)) { continue }
        $dest = Join-SharePath (Split-Path $src -Leaf)
        $sum = (Get-ChildItem -LiteralPath $dest -Recurse -File -Force -ErrorAction SilentlyContinue |
                Measure-Object -Property Length -Sum).Sum
        if ($null -ne $sum) { $bytes += [long]$sum }
    }
    $human = Format-Size $bytes
    $changedPart = ''
    if ($changedKnown) { $changedPart = "; $(Format-Size $changed) new or changed this run" }
    $took = Format-Duration $sw.Elapsed
    Write-LogLine "OK: backup complete ($human$changedPart, $took)"
    Write-Stamped "Backup complete. Your files are on the NAS ($human$changedPart) in $took."
    if ($changedKnown) {
        $toastBody = "NAZMan backup: $EntryName -- $(Format-Size $changed) new or changed in $took ($human total)."
    } else {
        $toastBody = "NAZMan backup: $EntryName -- $human copied in $took."
    }
    Show-Toast 'Backup finished' $toastBody
    Report-Heartbeat 'success' $bytes $changed ''
    return $true
}

function Show-Status {
    Write-Host "NAZMan PC backup: $EntryName"
    Write-Host "  server:   $ServerUrl"
    Write-Host "  share:    $RemotePath"
    if (Test-Path -LiteralPath $LogFile) {
        Write-Host "  recent activity:"
        Get-Content -LiteralPath $LogFile -Tail 5 | ForEach-Object { Write-Host "    $_" }
    } else {
        Write-Host "  no runs logged yet"
    }
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) {
        $info = $task | Get-ScheduledTaskInfo
        Write-Host "  schedule: automatic daily backup ($TIMER_TIME)"
        Write-Host "    last run: $($info.LastRunTime)"
        Write-Host "    next run: $($info.NextRunTime)"
    } else {
        Write-Host "  schedule: automatic backup not installed (run: $ScriptPath --install-scheduler)"
    }
    if (Test-Path -LiteralPath (Get-ShortcutPath)) {
        Write-Host '  start menu: "nazman-backup" -- run it any time to back up now'
    }
    Write-Host "  settings: $ConfPath"
    Write-Host "  log:      $LogFile"
}

function Install-Scheduler {
    if ($TIMER_TIME -notmatch '^\d{1,2}:\d{2}$') {
        Write-Host "TIMER_TIME in $ConfPath must be HH:MM (24 hour clock); got: $TIMER_TIME"
        exit 1
    }

    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$ScriptPath`""
    $trigger = New-ScheduledTaskTrigger -Daily -At $TIMER_TIME
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable

    # A password lets the task run while you are signed out (like the Linux
    # timer with linger); Task Scheduler stores it encrypted under your
    # account. Empty password: the backup only runs while you are signed in.
    $password = Read-Host 'Windows account password for unattended backups (leave empty to run only when signed in)' -AsSecureString

    try {
        if ($password.Length -gt 0) {
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
                -Settings $settings -Force `
                -User "$env:COMPUTERNAME\$env:USERNAME" -Password $password | Out-Null
            Write-Host "Automatic daily backup installed (every day at $TIMER_TIME)."
            Write-Host "Backups also run while you are signed out."
        } else {
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
                -Settings $settings -Force -User $env:USERNAME | Out-Null
            Write-Host "Automatic daily backup installed (every day at $TIMER_TIME, only while you are signed in)."
        }
    } catch {
        Write-Host "Could not register the scheduled task: $($_.Exception.Message)"
        exit 1
    }

    Install-Shortcut
}

function Uninstall-Scheduler {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Automatic backup removed. Your existing backups on the NAS are untouched."
    Write-Host 'The Start menu shortcut was kept -- remove it with --remove-shortcut if you do not want it.'
}

function Get-ShortcutPath {
    Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\nazman-backup.lnk'
}

function Install-Shortcut {
    if (-not (Test-Path -LiteralPath $StateDir)) {
        New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    }
    $lnkPath = Get-ShortcutPath
    try {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($lnkPath)
        $shortcut.TargetPath = 'powershell.exe'
        $shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$ScriptPath`""
        $shortcut.WorkingDirectory = $StateDir
        $shortcut.Description = 'Back up this PC to the NAZMan server now'
        $shortcut.WindowStyle = 1
        $shortcut.Save()
        Write-Host "Start menu shortcut created: $lnkPath"
        Write-Host 'Open the Start menu and pick "nazman-backup" whenever you want to back up now.'
    } catch {
        Write-Host "Could not create the Start menu shortcut: $($_.Exception.Message)"
        exit 1
    }
}

function Remove-Shortcut {
    $lnkPath = Get-ShortcutPath
    if (Test-Path -LiteralPath $lnkPath) {
        Remove-Item -LiteralPath $lnkPath -Force
        Write-Host 'Start menu shortcut removed. Your existing backups on the NAS are untouched.'
    } else {
        Write-Host 'No Start menu shortcut was installed.'
    }
}

$rawAction = 'run'
if ($args.Count -gt 0) { $rawAction = $args[0] }

if ($rawAction -in '-h', '--help') {
    Show-Usage
    exit 0
}

# Accept single- or double-dash commands: -status and --status mean the same.
$action = $rawAction -replace '^-+', '--'

Write-DefaultConf
if (Test-Path -LiteralPath $ConfPath) {
    try {
        . $ConfPath
    } catch {
        Write-Host "Could not read settings file ${ConfPath}: $($_.Exception.Message)"
        exit 1
    }
}
Check-SettingsChanges

switch ($action) {
    'run' {
        $mutex = New-Object System.Threading.Mutex($false, "nazman-backup-@@SLUG@@")
        if (-not $mutex.WaitOne(0)) {
            Write-Stamped 'Another backup run is already in progress; exiting.'
            exit 0
        }
        $ok = $false
        try {
            $ok = Invoke-Backup
        } finally {
            $mutex.ReleaseMutex() | Out-Null
            $mutex.Dispose()
        }
        if (-not $ok) { exit 1 }
    }
    '--status'              { Show-Status }
    '--install-scheduler'   { Install-Scheduler }
    '--uninstall-scheduler' { Uninstall-Scheduler }
    '--install-shortcut'    { Install-Shortcut }
    '--remove-shortcut'     { Remove-Shortcut }
    default {
        Write-Host "Unknown option: $action"
        Show-Usage
        exit 1
    }
}
'''


class PcBackupService:
    """Provisions and monitors per-(user, PC) backup entries."""

    def __init__(
        self,
        zfs: ZfsManager,
        nfs: NfsManager,
        snapshot: SnapshotManager,
        smb: SmbManager,
    ):
        self._zfs = zfs
        self._nfs = nfs
        self._snapshot = snapshot
        self._smb = smb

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
        platform: str = "linux",
        snapshot_on_finish: bool = True,
        retention: int = DEFAULT_RETENTION,
        client_spec: str = "*",
    ) -> PcBackupEntry:
        if platform not in _PLATFORMS:
            raise ValidationError(
                f"Platform must be one of: {', '.join(_PLATFORMS)}"
            )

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

        share_name = None
        if platform == "windows":
            if not self._smb.is_server_present():
                raise SmbError(
                    "Windows PC backups need Samba installed on this server. "
                    "Install it from the Share Data page (SMB install button) "
                    "or re-run the NAZMan installer with Samba selected."
                )
            share_name = SmbManager.share_name_for_pc(username, pc_label)
            self._assert_share_name_free(db, share_name, dataset)

        # zfs create refuses a dataset whose *direct* parent is missing, so
        # every level of the chain is created top-down: the parent dataset
        # (plus any missing ancestors of it), the per-user intermediate
        # dataset, then the leaf. Existing levels are reused rather than
        # rejected: deleting an entry keeps its data by default, so re-adding
        # the same user/PC must be able to pick it back up.
        if parent_rel:
            user_rel = f"{parent_rel}/{username}"
        else:
            user_rel = username
        leaf_rel = f"{user_rel}/{pc_label}"

        levels = []
        if parent_rel:
            rel_parts = parent_rel.split("/")
            for i in range(1, len(rel_parts) + 1):
                levels.append("/".join(rel_parts[:i]))
        levels.append(user_rel)
        levels.append(leaf_rel)

        created_child = False
        for rel in levels:
            if await self._zfs.dataset_exists(f"{pool_name}/{rel}"):
                continue
            await self._zfs.create_dataset(
                db, rel, pool_name, compression="lz4"
            )
            if rel == leaf_rel:
                created_child = True

        smb_user = None
        smb_password = None
        share_created = False
        try:
            if platform == "windows":
                smb_user = self._smb_username(username, pc_label)
                smb_password = secrets.token_urlsafe(18)
                await self._smb.ensure_user(smb_user, smb_password)
                await self._smb.set_share(
                    db, dataset, share_name=share_name, valid_users=smb_user,
                )
                share_created = True
            else:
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
                platform=platform,
                client_spec=client_spec,
                token=secrets.token_urlsafe(32),
                smb_user=smb_user,
                smb_password=smb_password,
                snapshot_on_finish=snapshot_on_finish,
                retention=retention,
            )
            db.add(entry)
            db.commit()
            db.refresh(entry)
            return entry
        except Exception:
            if share_created:
                with contextlib.suppress(Exception):
                    await self._smb.delete_share(db, dataset)
            if smb_user:
                with contextlib.suppress(Exception):
                    await self._smb.delete_user(smb_user)
            if created_child:
                with contextlib.suppress(Exception):
                    await run_zfs(
                        "destroy", "-R", dataset, timeout=120, check=False
                    )
            db.rollback()
            raise

    def _assert_share_name_free(self, db: Session, share_name: str,
                                dataset: str) -> None:
        """Reject a Windows entry whose SMB share name is already taken.

        PC backup shares are named ``<user>_<pc>``; neither component is
        unique alone, so two entries for the same user and PC label (even
        under different parents) would collide on one share name.
        """
        for other in self.list_entries(db):
            if other.dataset == dataset:
                continue
            if SmbManager.share_name_for_pc(
                other.username, other.pc_label
            ) == share_name:
                raise ValidationError(
                    f"The SMB share name '{share_name}' is already used by "
                    f"entry '{other.name}' (same user and PC label). Use a "
                    f"different user or PC label."
                )
        for share in self._smb.list_shares(db):
            if share.get("share_name") == share_name and \
                    share.get("dataset_name") != dataset:
                raise ValidationError(
                    f"The SMB share name '{share_name}' is already used by "
                    f"the share for '{share.get('dataset_name')}'."
                )

    @staticmethod
    def _smb_username(username: str, pc_label: str) -> str:
        slug = re.sub(r"[^a-z0-9-]", "-", f"{username}-{pc_label}".lower())
        slug = re.sub(r"-+", "-", slug).strip("-")[:20]
        return f"pc-{slug}-{secrets.token_hex(3)}"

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

        # Tear the Windows share down before any dataset destruction, while
        # delete_share's existence check can still see the dataset.
        if entry.platform == "windows":
            with contextlib.suppress(Exception):
                await self._smb.delete_share(db, dataset)
            if entry.smb_user:
                with contextlib.suppress(Exception):
                    await self._smb.delete_user(entry.smb_user)

        if destroy_dataset:
            _, stderr, returncode = await run_zfs(
                "destroy", "-R", dataset, timeout=300, check=False
            )
            if returncode != 0:
                raise DatasetError(
                    f"Failed to destroy dataset '{dataset}': {stderr.strip()}"
                )

        if entry.platform != "windows":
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
        changed_bytes: Optional[int] = None,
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

        self._journal_heartbeat(entry, status, bytes_transferred, changed_bytes)
        return entry

    @staticmethod
    def _journal_heartbeat(
        entry: PcBackupEntry,
        status: str,
        bytes_transferred: Optional[int],
        changed_bytes: Optional[int] = None,
    ) -> None:
        """Journal a finished run so the notification bell/message history
        shows it, the same way NAS backup sessions are journaled. A failure
        here must never break the heartbeat report."""
        if status == "success":
            level = "success"
            title = "PC backup finished"
            message = f"Backup '{entry.name}' completed"
            if changed_bytes is not None:
                message += f" ({_human_bytes(changed_bytes)} new or changed)"
            if entry.last_error:
                message += f" ({entry.last_error})"
        else:
            level = "error"
            title = "PC backup failed"
            message = f"Backup '{entry.name}' failed"
            if entry.last_error:
                message += f": {entry.last_error}"
        try:
            notification_store.add(
                level=level,
                title=title,
                message=message,
                source="pc-backup",
                bytes=bytes_transferred or None,
            )
        except Exception:
            logger.warning(
                "failed to journal PC backup heartbeat for '%s'", entry.name,
                exc_info=True,
            )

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
        if entry.platform == "windows":
            # PS single-quoted strings only need '' doubling; the entry name
            # is free text, everything else is generated or validated.
            replacements["@@NAME@@"] = entry.name.replace("'", "''")
            replacements["@@SMB_SHARE@@"] = SmbManager.share_name_for_pc(
                entry.username, entry.pc_label
            )
            replacements["@@SMB_USER@@"] = entry.smb_user or ""
            replacements["@@SMB_PASSWORD@@"] = entry.smb_password or ""
            template = _WINDOWS_SCRIPT_TEMPLATE
        else:
            template = _SCRIPT_TEMPLATE
        script = template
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
            "platform": entry.platform,
            "smb_share": (
                SmbManager.share_name_for_pc(entry.username, entry.pc_label)
                if entry.platform == "windows" else None
            ),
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