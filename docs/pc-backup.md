# Set Up PC Backups

Back up files from a PC or laptop to a nominated dataset on the server. Each
user and machine gets its own dataset, so one person's backup never mixes with
another's, and every backup can be snapshotted for versioning. Each entry has a
platform: **Linux** PCs use `rsync` over SSH (encrypted), **Windows 11** PCs use
`robocopy` over an SMB share. Either way the PC side is driven by a script
NAZMan generates for you — there is nothing to install or configure on the PC
beyond running the script.

> **Info:** This is for backing up *files from a PC*. To protect whole datasets
> onto a separate disk, see [Set Up NAS Backups](backup) instead.

## Before you start

- A pool with space for the backups (see [Set Up a Pool](pools)).
- For Linux entries, the **SSH server and rsync** on this server (installed by
  `prepare.sh`; otherwise `sudo apt install -y rsync openssh-server`); for
  Windows entries, the **Samba server installed** — if not, a warning card appears on the Share Data
  page with an install button (see [Share Data](shares)).
- *(Recommended)* A **NAS backup set** that will cover your backup datasets, so
  the backups themselves are protected off-disk. See
  [Protect the backups](#protect-the-backups-recommended) below.

## How it works

1. You create a **PC backup entry** (a user, a machine, and its platform).
2. NAZMan creates a **dataset** for that user/machine under a parent you choose,
   plus a way in: for Linux entries, an **SSH key** the PC makes itself, which
   can only reach that PC's own dataset; for Windows entries, an **SMB share**
   locked to a dedicated Samba account. Neither is tied to the PC's IP address,
   so a DHCP address change never breaks a backup.
3. NAZMan generates a **backup script** (`.sh` for Linux, `.ps1` for Windows).
   You hand it to the person at that PC.
4. They run it. Files copy into their dataset (`rsync` over SSH, or `robocopy`
   over SMB).
5. On each successful backup, NAZMan takes a **snapshot** of the dataset, giving
   you restore points. A **heartbeat** reports the last backup time to this page.

## Create a PC backup entry

Open the **PC Backups** page and click **Add PC Backup**. Fill in the dialog:

| Field | What to set |
|---|---|
| **Platform** | **Linux** (rsync over SSH) or **Windows 11** (SMB + robocopy script). Windows entries need Samba installed. |
| **User** | The user this backup belongs to, e.g. `alice`. Used to group datasets. |
| **PC label** | A short machine name, e.g. `laptop`. |
| **Name** | A label for the entry, e.g. `alice-laptop`. Left blank it defaults to `user-pc`. |
| **Parent dataset** | The dataset the new backup dataset hangs off, e.g. `tank/userbackups`. NAZMan creates `<parent>/<user>/<pc-label>` (and the parent too, if missing). |
| **Snapshot on finish** | Left **on** by default — takes a snapshot after each successful backup. |
| **Snapshots to keep** | Retention: how many snapshots to keep, e.g. `72`. |

Click **Create**. NAZMan creates the dataset (plus the share and Samba account
for Windows entries). A Linux entry shows **Not set up on the PC yet** until its
script has been run.

> **Tip:** A user with two machines gets two entries (and two datasets). The
> user level groups them: `tank/userbackups/alice/laptop` and
> `tank/userbackups/alice/desktop`. Windows shares are named
> `<user>_<pc>` (e.g. `alice_laptop`); two entries with the same user and PC
> label would collide and are rejected.

## Get the backup script

After creating the entry, click **Download script** and give the file to the
person at that PC. The script has the server, share path and secret credentials
already filled in. They follow the matching standalone guide — no NAZMan login
needed:

- Linux: [Back Up Your PC (Ubuntu)](/pc-backup-guide)
- Windows 11: [Back Up Your PC (Windows 11)](/pc-backup-guide-windows)

> **Info:** The script is per-entry. Each machine gets its own copy; the token
> ties it to that entry's heartbeat and snapshot settings. Treat it like a
> password: a Linux script can register a new key for its entry, and a Windows
> script carries that entry's Samba password.

> **Tip:** Deleting an entry removes it and its access (the Linux PC's
> key, or the SMB share and Samba account), but keeps the dataset and its backups —
> unless you tick the destructive option, which destroys the dataset and
> everything in it.

## Snapshots and retention

- **Snapshot on finish** (on by default) takes a snapshot every time a backup
  succeeds. These are your restore points.
- **Snapshots to keep** (retention) keeps the newest *N* snapshots and discards
  older ones, so the dataset cannot fill with restore points forever. Because
  retention is a *count*, the history window depends on how often the machine
  backs up: `72` kept with a daily backup is ~10 weeks; with an hourly backup it
  is ~3 days. Set it to the window you want.
- You can also schedule recurring snapshots from the [Snapshots](snapshots)
  page as a backstop, e.g. for a machine that is often switched off.

> **Info:** Snapshots are kept on the same disks as the data they protect. They
> guard against accidental deletion and corruption, **not** against drive
> failure — see [Protect the backups](#protect-the-backups-recommended).

## Protect the backups (recommended)

The backup datasets hold the only copy of your users' files, so back them up too:

1. Open the [NAS Backup](backup) page and add the **parent dataset** (e.g.
   `tank/userbackups`) to a backup group.
2. Back it up **daily**. NAZMan streams backups recursively, so one run covers
   every user/machine dataset under the parent.
3. Unchanged days cost nothing — NAZMan automatically skips (and discards)
   snapshots when nothing has changed in the parent or any dataset under it.

The **PC Backups** page shows which NAS backup groups cover each entry; an
**⚠ not covered** marker means the dataset is not yet in any backup group.

> **Warning:** If a snapshot you need has been pruned by retention **and** the
> dataset is not covered by a NAS backup, that point-in-time state is gone. Keep
> retention generous, or make sure the parent is in a backup set.

## Monitor backups

The **PC Backups** page shows, per entry:

- **Last backup** — when the heartbeat last reported (blank if never).
- **Size** — the backup's size on the NAS after the last run.
- **Snapshots** — whether snapshot-on-finish is on and how many are kept.
- **NAS backup** — which backup groups cover the dataset, or a warning if none do.

A backup that finished but could not copy everything (for example, a file the
user cannot read) shows **warnings**: hover over it for the reason. It still
counts as a restore point.

If a PC has had no good backup for 7 days, it is marked here and, with
[alerts](alerts) on, you get one message a day until it backs up again. Change
the limit with `PC_BACKUP_OVERDUE_DAYS` in `/etc/nazman/nazman.conf` (`0` turns
it off). The PC-side script reports its own history with `--status`.

## Recovering files

Each backup creates a snapshot, which is what a date-based file recovery uses:
pick a restore point and copy the needed files or folders back **without
overwriting** what is there. The self-service recovery screen is the next part of
this feature; until then the snapshots are in place and an administrator can
recover files from them on request.

> **Info:** Recovery never needs to disturb other users — each user/machine has
> its own dataset and snapshots.

## Troubleshooting

| Symptom | What to check |
|---|---|
| PC cannot connect | Linux: SSH (port 22) on this server is running and reachable. Windows: the share shows **Shared** on the SMB side of the Share Data page. The PC is on the same network as the server and can reach it. |
| Permission denied on the share | Linux: run the downloaded script again on the PC; it registers the PC afresh. If the SSH server limits who may log in (`AllowUsers`), add `nazman-backup`. Windows: the share's Samba account may be missing — delete the entry and re-create it to re-provision, or download a fresh script. |
| Heartbeat never appears | The script's token matches the entry; the PC can reach the NAZMan URL; run the script once manually and watch for errors. |
| Backup stops after a network change | Access is not tied to the PC's address, so only reachability matters: the PC must be able to reach the server's address again (different subnet, VPN off, etc.). |

**Linux entries made before SSH was used** (NFS export): download the script
again and run it on the PC. The old export is removed when the PC registers.
Older backups stay in the dataset beside the new `home` folder, and can be
deleted once you no longer need them.

The PC-side walkthroughs live on the standalone pages
[Back Up Your PC (Ubuntu)](/pc-backup-guide) and
[Back Up Your PC (Windows 11)](/pc-backup-guide-windows) — share the matching
URL with the person at the PC.