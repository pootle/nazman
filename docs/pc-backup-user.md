# Back Up Your PC (Ubuntu)

This guide is for the person whose PC is being backed up. You do **not** need to
log in to the server (NAZMan) — your administrator gives you a small script, and
you run it on your machine. It copies your files over the network to a private
backup folder on the server, and it can do so automatically on a schedule.

> **Info:** Backing up a **Windows 11** PC instead? Use the Windows guide:
> [`/pc-backup-guide-windows`](/pc-backup-guide-windows). Everything after
> "save the script" is otherwise the same.

> **Info:** Your backup is private to you. Each person and each machine has their
> own backup folder on the server.

## What you need

- **Ubuntu** (or another Linux). The script uses `rsync` and the NFS client.
- Your backup script (e.g. `nazman-backup-alice-laptop.sh`), from your
  administrator.
- Network access to the server.

## Step 1 — install the NFS client

Ubuntu ships `rsync` already, but usually not the NFS client. Open a terminal and:

```bash
sudo apt install -y nfs-common
```

If the script ever complains it is missing something, it will tell you the exact
command to run.

## Step 2 — save the script

Save your backup script somewhere you will remember, for example your home folder:

```bash
mv ~/Downloads/nazman-backup-alice-laptop.sh ~/nazman-backup.sh
chmod +x ~/nazman-backup.sh
```

The script already knows the server, the backup folder and your secret token, so
there is usually nothing to edit.

## Step 3 — choose what to back up (optional)

By default the script backs up your home folder, skipping obvious junk (trash,
caches, thumbnails). To change what is backed up, open the settings file — it is
created the first time you run the script:

```bash
nano ~/.config/nazman-backup.conf
```

| Setting | Meaning |
|---|---|
| `SOURCES` | Folders to back up, e.g. `SOURCES=("$HOME/Documents" "$HOME/Pictures")`. Each one appears in your backup under its own name. |
| `EXCLUDES` | Folder names to skip, at any depth, e.g. `("Trash" ".cache" ".thumbnails")`. |
| `MIRROR` | `1` = also remove from the backup any file you delete here. Use with care. |
| `TIMER_TIME` | Time of day (24h) for the automatic daily backup, e.g. `"02:30"`. |

If you are unsure, leave the defaults. Changes apply to every run, manual and
automatic.

## Step 4 — run your first backup

```bash
~/nazman-backup.sh
```

The first run copies everything, so it can take a while depending on how much
data you have. Progress is shown as it goes. When it finishes it prints a summary
and reports back to the server that the backup succeeded.

> **Tip:** Your first backup creates the restore points. After that, each run only
> copies what changed, so later runs are quick.

## Step 5 — make it automatic (recommended)

To back up on a schedule without thinking about it:

```bash
~/nazman-backup.sh --install-timer
```

This sets up a timer that runs your backup daily at the time in your settings
file, even when you are not logged in, and catches up if a run was missed (for
example while the laptop was asleep or switched off).

> **Info:** For the timer to work unattended, the backup share must mount at
> boot. If a mount is missing, the script prints the exact line to add to
> `/etc/fstab` — adding it once makes everything automatic.

## Check on your backups

To see when you last backed up and what happened:

```bash
~/nazman-backup.sh --status
```

Your administrator can also see your last backup time and size on the server.

## Recover a file or folder

If you need to get a file or folder back — for example you deleted it, or want
the version from a few weeks ago — **contact your administrator**. They can
recover it from your backup snapshots to a safe location without touching the
files you have now.

> **Info:** A self-service "recover to a date" screen is planned for a future
> update. Until then, your administrator recovers files for you.

## Troubleshooting

| Problem | What to do |
|---|---|
| `mount.nfs: command not found` | Run `sudo apt install -y nfs-common` (Step 1). |
| The script cannot reach the server | Check you are on the same network as the server, and that the server is on. |
| `Permission denied` | Tell your administrator — your backup folder or share may need re-creating. |
| The timer does not seem to run | Run `~/nazman-backup.sh --status`. If needed, run `--install-timer` again. |
| Backup is slow | The first run copies everything. Later runs only copy changes, so they are much faster. |

If you are still stuck, ask your administrator — they can see your backup status
and the script's log on the server.