# Back Up Your PC (Ubuntu)

This guide is for the person whose PC is being backed up. You do **not** need to
log in to the server (NAZMan). Your administrator gives you a small script; you
run it once, choose your folders, and after that it backs up by itself.

> **Info:** Backing up a **Windows 11** PC instead? Use the Windows guide:
> [`/pc-backup-guide-windows`](/pc-backup-guide-windows).

> **Info:** Your files travel over an encrypted connection to a folder that only
> this PC can reach. The server's administrator can also read it.

## Step 1: run the script

You need the script (e.g. `nazman-backup-alice-laptop.sh`) and to be on the same
network as the server. Open a terminal and run it:

```bash
bash ~/Downloads/nazman-backup-alice-laptop.sh
```

If anything is missing, it tells you the exact command to install it. Do not use
`sudo` for the script itself.

> **Warning:** Treat the script like a password. Once setup has finished you can
> delete the downloaded copy.

## Step 2: choose what to back up

A window lists the folders in your home folder with their sizes. Tick the ones
you want, or tick `~` for everything in your home folder. **Refresh** measures the
folders again, for example after some tidying up; it goes back to your last saved
ticks. You can then add folders from elsewhere, such as a second disk. Caches and
the trash are skipped.

Folders marked **[mounted]** are on another disk or a network share. They are
never included unless you tick them, even when they sit inside a folder you
ticked.

The first backup then starts. It copies everything, so it can take a while;
later ones only copy what changed.

## After that

Nothing to do. While you are logged in, the PC checks once an hour and backs up
if the last backup is about a day old and the server can be reached. If the PC
was off or away from home, it catches up when it is back.

If a backup fails you get a notification, at most about once a day.

### Change your folders

Open **NAZMan Backup** from your applications, or run:

```bash
~/.local/bin/nazman-backup --choose
```

Changes apply from the next backup. Folders you untick stay on the server as
they were.

### Back up now

Right-click **NAZMan Backup** in your applications and pick **Back up now**, or:

```bash
~/.local/bin/nazman-backup
```

### Check on your backups

```bash
~/.local/bin/nazman-backup --status
```

## Get files back

To copy your whole latest backup into a new folder:

```bash
~/.local/bin/nazman-backup --restore ~/restored
```

It only writes to an empty folder, so it never overwrites your files. For an
older version of a file, ask your administrator: the server keeps a restore
point from each backup.

## Settings

These are in `~/.config/nazman-backup/`:

| File | What it holds |
|---|---|
| `folders` | The chosen folders, one per line. |
| `excludes` | Names and patterns to skip, one per line. |
| `settings` | `MIRROR=1` also removes files from the current backup when you delete them here (restore points keep them). `EVERY_HOURS` sets how often to back up. |

## Troubleshooting

| Problem | What to do |
|---|---|
| The script cannot reach the server | Check you are on the same network as the server, and that the server is on. |
| `Permission denied` or `Host key verification failed` | Run the script from your administrator again: it sets up the connection afresh and keeps your folders. |
| "Some files could not be copied" | Usually files you are not allowed to read. Everything else was backed up. |
| Stop backing up this PC | Run `~/.local/bin/nazman-backup --uninstall`. Your backup stays on the server. |
