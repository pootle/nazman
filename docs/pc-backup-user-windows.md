# Back Up Your PC (Windows 11)

This guide is for the person whose PC is being backed up. You do **not** need to
log in to the server (NAZMan) — your administrator gives you a small script, and
you run it on your PC. It copies your files over the network to a private backup
folder on the server, and it can do so automatically on a schedule.

> **Info:** Your backup is private to you. Each person and each machine has their
> own backup folder on the server, and only your script can reach it.

## What you need

- **Windows 11**. Everything the script uses (PowerShell, `robocopy`, the SMB
  network client and Task Scheduler) ships with Windows — there is nothing to
  install.
- Your backup script (`nazman-backup.ps1`), from your
  administrator.
- Network access to the server.

## Step 1 — save the script

Save your backup script somewhere permanent, for example your Documents folder:
move it out of Downloads and **leave it there** — the automatic schedule runs the
script from wherever you saved it, so moving it later breaks the schedule.

The script already knows the server, the backup folder and your secret
credentials, so there is usually nothing to edit.

## Step 2 — run your first backup

Open **Start**, type `powershell`, open **Windows PowerShell**, and run (adjust
the path to where you saved the script):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\Documents\nazman-backup.ps1"
```

The first run copies everything, so it can take a while depending on how much
data you have. Progress is shown as it goes. When it finishes it prints a summary
and reports back to the server that the backup succeeded.

> **Tip:** Your first backup creates the restore points. After that, each run only
> copies what changed, so later runs are quick.

## Step 3 — choose what to back up (optional)

By default the script backs up your Desktop, Documents, Downloads, Pictures,
Music and Videos folders. To change what is backed up, open the settings file —
it is created the first time you run the script:

```powershell
notepad "$HOME\.config\nazman-backup.conf"
```

| Setting | Meaning |
|---|---|
| `$SOURCES` | Folders to back up, one quoted path per line, e.g. `"$HOME\Documents\Projects"`. Each one appears in your backup under its own name. |
| `$EXCLUDES` | Folder names to skip, at any depth, e.g. `@('AppData')`. |
| `$MIRROR` | `1` = also remove from the backup any file you delete here. Use with care. |
| `$TIMER_TIME` | Time of day (24h) for the automatic daily backup, e.g. `'02:30'`. |

> **Info:** If you use **OneDrive**, your Documents and other folders may live
> inside your OneDrive folder instead — add it to `$SOURCES`, e.g.
> `"$HOME\OneDrive"`, so those files are included.

If you are unsure, leave the defaults. Save the file after editing; changes apply
to every run, manual and automatic.

> **Info:** The next time you run the script after changing the settings file,
> it checks the folders you list and prints a note if any of them are on a
> removable (USB) disk or are network folders — so you can see exactly what
> will be included in your backups. (A USB *hard disk* usually looks like a
> normal local disk to Windows, so it is not flagged.)

## Step 4 — make it automatic (recommended)

To back up on a schedule without thinking about it:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\Documents\nazman-backup.ps1" --install-scheduler
```

This registers a daily task in Windows Task Scheduler at the time in your
settings file. It will ask for your **Windows account password** (optional) so
backups also run while you are signed out; leave it empty and the backup only
runs while you are signed in. A missed run (PC off or asleep at the time) is
caught up at the next opportunity. The command also adds a **"nazman-backup"**
Start menu entry (see below).

## Back up now

Whenever you want an immediate backup, open the Start menu and pick
**nazman-backup** — it runs your backup in a window showing progress, exactly
like running the script by hand. (If the entry is missing, run the script with
`--install-shortcut`; `--remove-shortcut` takes it away again.)

> **Info:** While a backup runs, Windows shows you a notification when it
> starts and when it finishes (or fails). Notifications only appear while you
> are signed in — a backup that runs while you are signed out still happens,
> it just records the result in the log instead of popping up. If you never
> see popups, check that Windows notifications are enabled for the PC.

## Check on your backups

To see when you last backed up and what happened:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\Documents\nazman-backup.ps1" --status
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
| "File ... is not digitally signed" or "running scripts is disabled on this system" | Windows blocks hand-typed scripts by default. Launch the script with the full `powershell -NoProfile -ExecutionPolicy Bypass -File ...` command from this guide — or use the **nazman-backup** Start menu entry, which does this for you. Double-clicking the file opens it in Notepad instead of running it. |
| The script cannot reach the server | Check you are on the same network as the server, and that the server is on. |
| `System error 1326` / access denied on the share | Your script's credentials no longer match the server — ask your administrator to download you a fresh script. |
| The automatic backup does not seem to run | Run `--status` to see the schedule. If needed, run `--install-scheduler` again. The PC must be on (it can be locked, but not switched off) for a scheduled run to happen. |
| I never see the start/finish popups | Toasts only appear while you are signed in and Windows notifications are enabled. The backup itself is unaffected — check `--status` or the log for the result. |
| The "nazman-backup" Start menu entry is missing | Run the script with `--install-shortcut` to add it again. |
| Backup is slow | The first run copies everything. Later runs only copy changes, so they are much faster. |
| My Documents are missing from the backup | You probably use OneDrive — see the note in Step 3. |

If you are still stuck, ask your administrator — they can see your backup status
and the script's log on the server.
