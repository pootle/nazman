"""The backup script handed to Linux PCs (rsync over SSH).

``@@PLACEHOLDER@@`` markers are filled in per entry by
``PcBackupService.render_script``; the rest is shipped verbatim.  The PC makes
its own SSH key and registers it with the entry's token, and the NAS limits
that key to the entry's folder.
"""

LINUX_SCRIPT = r'''#!/usr/bin/env bash
#
# NAZMan PC backup for Linux
#
# Copies the folders you choose to your private folder on the NAS, over an
# encrypted connection. Run it once to set up; after that it backs up by itself
# about once a day, whenever this PC is on and can reach the NAS.
#
#   nazman-backup                back up now (sets up on the first run)
#   nazman-backup --choose       change which folders are backed up
#   nazman-backup --status       show the last backup
#   nazman-backup --restore DIR  copy your whole backup from the NAS into DIR
#   nazman-backup --uninstall    stop automatic backups on this PC

set -uo pipefail

# -- Generated values (this file holds a secret: do not share it) -----------
ENTRY_NAME=@@NAME@@
NAS_HOST=@@NAS_HOST@@
SERVER_URL=@@SERVER_URL@@
TOKEN=@@TOKEN@@
SSH_USER=@@SSH_USER@@

CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/nazman-backup"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/nazman-backup"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
INSTALLED="$HOME/.local/bin/nazman-backup"
SELF="$(readlink -f "$0")"
HOME_DIR="$(readlink -f "$HOME")"

FOLDERS="$CONF_DIR/folders"
EXCLUDES="$CONF_DIR/excludes"
SETTINGS="$CONF_DIR/settings"
KEY="$CONF_DIR/id_ed25519"
KNOWN_HOSTS="$CONF_DIR/known_hosts"
SSH_CONFIG="$CONF_DIR/ssh_config"
LOG_FILE="$STATE_DIR/backup.log"
LAST_OK="$STATE_DIR/last-success"
LAST_REPORTED_ERROR="$STATE_DIR/last-reported-error"

# -- Settings (the settings file overrides these) ---------------------------
MIRROR=0
EVERY_HOURS=20
SSH_PORT=22

say() { printf '%s\n' "$*"; }

log_line() {
    mkdir -p "$STATE_DIR"
    if [[ -f "$LOG_FILE" && "$(stat -c%s "$LOG_FILE")" -gt 1048576 ]]; then
        tail -n 500 "$LOG_FILE" > "$LOG_FILE.tmp" && mv "$LOG_FILE.tmp" "$LOG_FILE"
    fi
    printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >> "$LOG_FILE"
}

load_settings() {
    # shellcheck disable=SC1090
    [[ -f "$SETTINGS" ]] && source "$SETTINGS"
    return 0
}

write_defaults() {
    mkdir -p "$CONF_DIR" "$STATE_DIR"
    chmod 700 "$CONF_DIR"
    [[ -f "$SETTINGS" ]] || cat > "$SETTINGS" <<'EOF'
# NAZMan backup settings

# 1 = when you delete a file here, delete it from the current backup too.
# Older restore points on the NAS still have it. 0 = keep it in the backup.
MIRROR=0

# Back up again once this many hours have passed since the last good backup.
EVERY_HOURS=20

# Uncomment if the NAS address changes:
# NAS_HOST="192.168.1.10"
# SERVER_URL="http://192.168.1.10:8080"
# SSH_PORT=22
EOF
    [[ -f "$EXCLUDES" ]] || cat > "$EXCLUDES" <<'EOF'
# One pattern per line; matching files and folders are not backed up.
.cache/
.thumbnails/
.Trash-*/
.local/share/Trash/
.local/state/nazman-backup/
.config/nazman-backup/
node_modules/
__pycache__/
EOF
}

write_ssh_config() {
    cat > "$SSH_CONFIG" <<EOF
Host nazman
    HostName $NAS_HOST
    Port $SSH_PORT
    User $SSH_USER
    IdentityFile "$KEY"
    IdentitiesOnly yes
    IdentityAgent none
    BatchMode yes
    HostKeyAlias nazman
    UserKnownHostsFile "$KNOWN_HOSTS"
    GlobalKnownHostsFile /dev/null
    StrictHostKeyChecking yes
    ConnectTimeout 15
    ServerAliveInterval 15
    ServerAliveCountMax 4
EOF
}

require_tools() {
    local missing=() bin
    for bin in rsync ssh ssh-keygen curl flock; do
        command -v "$bin" >/dev/null 2>&1 || missing+=("$bin")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
        say "Missing: ${missing[*]}. Install with:"
        say "    sudo apt install -y rsync openssh-client curl util-linux"
        return 1
    fi
}

json_text() {
    printf '%s' "$1" | tr '\n\t\r' '   ' | tr -d '\000-\037' | sed 's/\\/\\\\/g; s/"/\\"/g'
}

# The body goes through stdin so the token never shows in the process list.
post() {  # $1=path  $2=json fields
    printf '{"token": "%s", %s}' "$TOKEN" "$2" | curl -fsS -m 60 -X POST \
        -H 'Content-Type: application/json' --data-binary @- "$SERVER_URL/api/pc-backups/$1"
}

report() {  # $1=status  $2=bytes  $3=changed bytes  $4=message
    local fields="\"status\": \"$1\""
    [[ -n "${2:-}" ]] && fields+=", \"bytes\": $2"
    [[ -n "${3:-}" ]] && fields+=", \"changed_bytes\": $3"
    [[ -n "${4:-}" ]] && fields+=", \"error\": \"$(json_text "${4:0:400}")\""
    post heartbeat "$fields" >/dev/null 2>&1 \
        || say "Note: could not report to NAZMan at $SERVER_URL."
}

notify_user() {
    command -v notify-send >/dev/null 2>&1 \
        && notify-send -a "NAZMan Backup" "NAZMan Backup" "$1" 2>/dev/null
    return 0
}

register() {
    [[ -f "$KEY" ]] || ssh-keygen -q -t ed25519 -N '' -C nazman-backup -f "$KEY" || return 1
    local host_keys
    if ! host_keys="$(post register-key "\"public_key\": \"$(json_text "$(cat "$KEY.pub")")\"")"; then
        say "Could not register this PC with NAZMan at $SERVER_URL."
        return 1
    fi
    grep -E '^(ssh|ecdsa)-' <<<"$host_keys" | sed 's/^/nazman /' > "$KNOWN_HOSTS"
    [[ -s "$KNOWN_HOSTS" ]] || { say "NAZMan sent no server identity."; rm -f "$KNOWN_HOSTS"; return 1; }
}

# One du per folder, from inside it: a single du given every folder has been
# seen to report a wildly wrong size for one of them.
folder_sizes() {
    timeout 15 bash -c 'for path; do
        size="$(cd -- "$path" 2>/dev/null && du -sxh . 2>/dev/null | cut -f1)"
        [[ -n "$size" ]] && printf "%s\t%s\n" "$size" "$path"
    done' _ "$@"
}

remote_shell() { printf "ssh -F '%s'" "$SSH_CONFIG"; }

# -- Choosing folders -------------------------------------------------------

have_window() { [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] && command -v zenity >/dev/null 2>&1; }

message() {
    if have_window; then zenity --info --title="NAZMan Backup" --no-markup --text="$1" 2>/dev/null
    else say "$1"; fi
}

short_path() {
    if [[ "$1" == "$HOME_DIR" ]]; then printf '~'
    elif [[ "$1" == "$HOME_DIR"/* ]]; then printf '~/%s' "${1#"$HOME_DIR"/}"
    else printf '%s' "$1"; fi
}

full_path() {
    case "$1" in
        '~')   printf '%s' "$HOME_DIR" ;;
        '~/'*) printf '%s/%s' "$HOME_DIR" "${1#'~/'}" ;;
        *)     printf '%s' "$1" ;;
    esac
}

load_mounts() {
    local line; MOUNTS=()
    while IFS= read -r line; do MOUNTS+=("$(printf '%b' "$line")"); done \
        < <(findmnt -rno TARGET 2>/dev/null)
}

mount_of() {  # the mount that holds $1, which must be a resolved path
    local mount best=/
    for mount in "${MOUNTS[@]}"; do
        [[ "$1" == "$mount" || "$1" == "$mount"/* ]] && [[ ${#mount} -gt ${#best} ]] && best="$mount"
    done
    printf '%s' "$best"
}

# On another disk or a network share, directly or through a link.
is_mounted() {
    local mount
    for mount in "${MOUNTS[@]}"; do [[ "$1" == "$mount" ]] && return 0; done
    [[ "$(mount_of "$(readlink -f "$1")")" != "$(mount_of "$HOME_DIR")" ]]
}

choose_folders() {
    write_defaults
    load_mounts
    local -A chosen=() listed=() size=() mounted=()
    local -a rows=() paths=() local_paths=() picked=()
    local line path name state mount whole=0 first=1

    if [[ -s "$FOLDERS" ]]; then
        first=0
        while IFS= read -r line; do [[ -n "$line" ]] && chosen["$line"]=1; done < "$FOLDERS"
    fi

    for path in "$HOME_DIR"/*/ "$HOME_DIR"/.config/ "$HOME_DIR"/.ssh/ "$HOME_DIR"/.gnupg/ \
                "$HOME_DIR"/.mozilla/ "$HOME_DIR"/.thunderbird/; do
        path="${path%/}"
        [[ -d "$path" && "$path" != *$'\n'* ]] || continue
        paths+=("$path"); listed["$(short_path "$path")"]=1
        # Backups stop at mounts, so any deeper down get a row of their own.
        for mount in "${MOUNTS[@]}"; do
            name="$(short_path "$mount")"
            [[ "$mount" == "$path"/* && "${mount#"$path"}" != */.* && "$mount" != *$'\n'* \
                && -z "${listed[$name]:-}" ]] || continue
            paths+=("$mount"); listed["$name"]=1
        done
    done
    # Folders added earlier stay listed, even if their disk is unplugged now.
    for name in "${!chosen[@]}"; do
        [[ "$name" == '~' || -n "${listed[$name]:-}" ]] && continue
        paths+=("$(full_path "$name")")
    done

    for path in "${paths[@]}"; do
        if is_mounted "$path"; then mounted["$path"]=1; else local_paths+=("$path"); fi
    done

    say "Looking at your folders ..."
    while IFS=$'\t' read -r line path; do size["$path"]="$line"; done \
        < <(folder_sizes "${local_paths[@]}")

    state=FALSE; [[ -n "${chosen['~']:-}" ]] && state=TRUE
    rows=("$state" '~' "everything in your home folder, except mounted folders")
    for path in "${paths[@]}"; do
        name="$(short_path "$path")"
        state=FALSE
        if [[ -n "${chosen[$name]:-}" ]]; then state=TRUE
        elif [[ $first -eq 1 && -z "${mounted[$path]:-}" && "$name" != '~/.'* && "$name" != '~/snap' ]]; then state=TRUE; fi
        line="${size[$path]:-}"
        [[ -n "${mounted[$path]:-}" ]] && line="[mounted]"
        rows+=("$state" "$name" "$line")
    done

    local result
    if have_window; then
        result="$(zenity --list --checklist --title="NAZMan Backup" --width=620 --height=560 \
            --text="Choose the folders to back up:" --extra-button="Refresh" --separator=$'\n' --print-column=2 \
            --column="Back up" --column="Folder" --column="Size" "${rows[@]}" 2>/dev/null)" || {
            [[ "$result" == Refresh ]] || return 1
            choose_folders
            return
        }
    elif [[ -t 0 ]] && command -v whiptail >/dev/null 2>&1; then
        local -a items=(); local i
        for ((i = 0; i < ${#rows[@]}; i += 3)); do
            state=OFF; [[ "${rows[i]}" == TRUE ]] && state=ON
            items+=("${rows[i+1]}" "${rows[i+2]:- }" "$state")
        done
        result="$(whiptail --title "NAZMan Backup" --separate-output --checklist \
            "Choose the folders to back up (Space selects, Enter confirms):" \
            22 76 14 "${items[@]}" 3>&1 1>&2 2>&3)" || return 1
    else
        say "Cannot show the folder chooser here. List one folder per line in:"
        say "    $FOLDERS"
        return 1
    fi
    while IFS= read -r line; do [[ -n "$line" ]] && picked+=("$line"); done <<<"$result"

    # Other places, e.g. a second disk.
    if have_window; then
        while zenity --question --title="NAZMan Backup" --default-cancel \
                --ok-label="Add a folder" --cancel-label="Done" \
                --text="Add a folder that was not in the list, such as one on another disk?" 2>/dev/null; do
            line="$(zenity --file-selection --directory --title="Add a folder to back up" 2>/dev/null)" || continue
            picked+=("$(short_path "$(readlink -f "$line")")")
        done
    else
        while read -r -p "Add another folder (full path, or Enter to finish): " line && [[ -n "$line" ]]; do
            if [[ -d "$line" ]]; then picked+=("$(short_path "$(readlink -f "$line")")")
            else say "Not a folder: $line"; fi
        done
    fi

    if [[ ${#picked[@]} -eq 0 ]]; then
        message "No folders were chosen, so nothing has been changed."
        return 1
    fi
    # "~" covers the rest of the home folder, but not what is mounted in it.
    for name in "${picked[@]}"; do [[ "$name" == '~' ]] && whole=1; done
    for name in "${picked[@]}"; do
        [[ $whole -eq 1 && "$name" == '~/'* ]] && ! is_mounted "$(full_path "$name")" && continue
        printf '%s\n' "$name"
    done | awk '!seen[$0]++' > "$FOLDERS.tmp"
    mv "$FOLDERS.tmp" "$FOLDERS"
    message "Saved. These folders will be backed up:

$(cat "$FOLDERS")

Folders you stop backing up are kept on the NAS as they were."
}

# -- Backing up -------------------------------------------------------------

nas_reachable() {
    timeout 6 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$NAS_HOST" "$SSH_PORT" 2>/dev/null
}

age_hours() {  # hours since file $1 was touched; large when missing
    [[ -f "$1" ]] || { echo 999999; return; }
    echo $(( ($(date +%s) - $(stat -c%Y "$1")) / 3600 ))
}

fail_backup() {
    log_line "FAILED: $1"
    say "Backup failed: $1"
    # The hourly check retries by itself: tell people once a day, not hourly.
    if [[ $AUTO -eq 0 || "$(age_hours "$LAST_REPORTED_ERROR")" -ge "$EVERY_HOURS" ]]; then
        report error "" "" "$1"
        [[ -t 1 ]] || notify_user "Backup failed: $1"
        touch "$LAST_REPORTED_ERROR"
    fi
    return 1
}

copy_group() {  # $1=folder on the NAS, rest=sources; adds to TOTAL and CHANGED
    local dest="$1" out="$STATE_DIR/rsync.out" err="$STATE_DIR/rsync.err" rc n; shift
    local -a args=(-a --no-owner --no-group --no-devices --no-specials --relative
                   --one-file-system --partial --stats --no-human-readable
                   --no-protect-args --exclude-from="$EXCLUDES" -e "$(remote_shell)")
    [[ "$MIRROR" == "1" ]] && args+=(--delete)
    [[ -t 1 ]] && args+=(--info=progress2)
    LC_ALL=C.UTF-8 rsync "${args[@]}" -- "$@" "nazman:$dest/" 2> >(tee "$err" >&2) | tee "$out"
    rc=${PIPESTATUS[0]}
    n="$(tr -d ',' < "$out" | sed -n 's/^Total file size: \([0-9]*\).*/\1/p')"
    TOTAL=$((TOTAL + ${n:-0}))
    n="$(tr -d ',' < "$out" | sed -n 's/^Total transferred file size: \([0-9]*\).*/\1/p')"
    CHANGED=$((CHANGED + ${n:-0}))
    # 24: files vanished while copying, which is normal on a PC in use.
    [[ $rc -eq 24 ]] && rc=0
    return "$rc"
}

run_backup() {
    exec 9>"$STATE_DIR/backup.lock"
    if ! flock -n 9; then
        say "A backup is already running."
        return 0
    fi
    require_tools || return 1
    write_ssh_config
    if [[ ! -s "$FOLDERS" ]]; then
        fail_backup "no folders have been chosen (run: nazman-backup --choose)"; return 1
    fi

    local -a home_src=() other_src=() problems=()
    local line path
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        path="$(readlink -f "$(full_path "$line")")"
        if [[ -z "$path" || ! -d "$path" ]]; then problems+=("folder not found: $line")
        elif [[ "$path" == "$HOME_DIR" ]]; then home_src+=("$HOME_DIR/./")
        elif [[ "$path" == "$HOME_DIR"/* ]]; then home_src+=("$HOME_DIR/./${path#"$HOME_DIR"/}")
        else other_src+=("/.$path"); fi
    done < "$FOLDERS"
    if [[ $((${#home_src[@]} + ${#other_src[@]})) -eq 0 ]]; then
        fail_backup "none of the chosen folders exist"; return 1
    fi

    TOTAL=0; CHANGED=0
    local rc
    copy_and_check() {
        copy_group "$@"; rc=$?
        [[ $rc -eq 0 ]] && return 0
        if [[ $rc -eq 23 ]]; then
            problems+=("some files could not be copied: $(grep -m1 -E 'failed|denied|error' "$STATE_DIR/rsync.err")")
            return 0
        fi
        fail_backup "rsync stopped with code $rc: $(grep -v '^$' "$STATE_DIR/rsync.err" | head -n1)"
        return 1
    }
    say "Backing up to $NAS_HOST ..."
    if [[ ${#home_src[@]} -gt 0 ]]; then copy_and_check home "${home_src[@]}" || return 1; fi
    if [[ ${#other_src[@]} -gt 0 ]]; then copy_and_check other "${other_src[@]}" || return 1; fi

    touch "$LAST_OK"; rm -f "$LAST_REPORTED_ERROR"
    if [[ ${#problems[@]} -gt 0 ]]; then
        line="$(printf '%s; ' "${problems[@]}")"; line="${line%; }"
        log_line "DONE WITH WARNINGS: $line"
        say "Backup finished, but $line"
        report partial "$TOTAL" "$CHANGED" "$line"
    else
        log_line "OK: $TOTAL bytes backed up, $CHANGED new or changed"
        say "Backup complete."
        report success "$TOTAL" "$CHANGED" ""
        [[ $AUTO -eq 1 || -t 1 ]] || notify_user "Backup complete."
    fi
}

auto_backup() {
    [[ "$(age_hours "$LAST_OK")" -ge "$EVERY_HOURS" ]] || return 0
    nas_reachable || return 0
    run_backup
}

# -- Setup ------------------------------------------------------------------

install_timer() {
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/nazman-backup.service" <<EOF
[Unit]
Description=NAZMan PC backup

[Service]
Type=oneshot
ExecStart="$INSTALLED" --auto
Nice=10
IOSchedulingClass=idle
EOF
    cat > "$UNIT_DIR/nazman-backup.timer" <<EOF
[Unit]
Description=Check hourly whether a NAZMan backup is due

[Timer]
OnCalendar=hourly
Persistent=true
RandomizedDelaySec=5min

[Install]
WantedBy=timers.target
EOF
    systemctl --user daemon-reload && systemctl --user enable --now nazman-backup.timer
}

install_launcher() {
    mkdir -p "$APPS_DIR"
    local terminal=true
    command -v zenity >/dev/null 2>&1 && terminal=false
    cat > "$APPS_DIR/nazman-backup.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=NAZMan Backup
Comment=Choose which folders are backed up to the NAS
Exec="$INSTALLED" --choose
Icon=folder-remote
Terminal=$terminal
Categories=Utility;
Actions=run;

[Desktop Action run]
Name=Back up now
Exec=systemd-run --user "$INSTALLED"
EOF
}

setup() {
    require_tools || return 1
    say "Setting up backups of this PC to $NAS_HOST ($ENTRY_NAME)"
    write_defaults
    load_settings
    register || return 1
    write_ssh_config
    if ! rsync --list-only -e "$(remote_shell)" nazman: >/dev/null; then
        say "NAZMan accepted this PC, but the SSH connection to $NAS_HOST failed."
        return 1
    fi
    mkdir -p "$(dirname "$INSTALLED")"
    if [[ "$SELF" != "$INSTALLED" ]]; then
        install -m 700 "$SELF" "$INSTALLED" || return 1
    fi
    if [[ ! -s "$FOLDERS" ]] && ! choose_folders; then
        say "Choose your folders later with: $INSTALLED --choose"
        return 1
    fi
    install_launcher
    if install_timer; then say "Automatic backups are on: about once a day while this PC is on."
    else say "Could not turn on automatic backups; run $INSTALLED yourself to back up."; fi
    say "To change your folders later, open \"NAZMan Backup\" from your applications."
    say ""
    run_backup
}

restore() {
    local target="${1:-}"
    [[ -n "$target" ]] || { say "Say where to put the files, e.g.: nazman-backup --restore ~/restored"; return 1; }
    mkdir -p "$target" || return 1
    if [[ -n "$(ls -A "$target")" ]]; then
        say "$target is not empty. Use a new folder so nothing is overwritten."
        return 1
    fi
    write_ssh_config
    rsync -a --no-owner --no-group --info=progress2 -e "$(remote_shell)" nazman:./ "$target/" \
        && say "Your backup is in $target"
}

show_status() {
    say "NAZMan backup: $ENTRY_NAME, to $NAS_HOST"
    if [[ -f "$LAST_OK" ]]; then say "Last good backup: $(date -r "$LAST_OK" '+%Y-%m-%d %H:%M')"
    else say "Last good backup: never"; fi
    if systemctl --user is-active --quiet nazman-backup.timer 2>/dev/null; then say "Automatic: on"
    else say "Automatic: off"; fi
    say "Folders:"; sed 's/^/    /' "$FOLDERS" 2>/dev/null || say "    none chosen"
    say "Recent:"; tail -n 5 "$LOG_FILE" 2>/dev/null | sed 's/^/    /'
    say "Settings: $CONF_DIR"
}

uninstall() {
    systemctl --user disable --now nazman-backup.timer 2>/dev/null
    rm -f "$UNIT_DIR/nazman-backup.service" "$UNIT_DIR/nazman-backup.timer" \
          "$APPS_DIR/nazman-backup.desktop" "$INSTALLED"
    systemctl --user daemon-reload 2>/dev/null
    say "Automatic backups removed. Your backup on the NAS and $CONF_DIR are untouched."
}

main() {
    AUTO=0
    mkdir -p "$STATE_DIR"
    load_settings
    case "${1:-}" in
        '')          if [[ "$SELF" != "$INSTALLED" || ! -s "$KNOWN_HOSTS" ]]; then setup; else run_backup; fi ;;
        --auto)      AUTO=1; auto_backup ;;
        --choose)    choose_folders ;;
        --status)    show_status ;;
        --restore)   restore "${2:-}" ;;
        --uninstall) uninstall ;;
        *)           sed -n '3,14p' "$SELF" | sed 's/^# \{0,1\}//'
                     [[ "$1" == -h || "$1" == --help ]] ;;
    esac
}

main "$@"
exit
'''
