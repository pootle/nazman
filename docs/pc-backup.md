# Set Up PC Backups

Back up files from a PC or laptop to a nominated dataset on the server. Each
user and machine gets its own dataset, so one person's backup never mixes with
another's, and every backup can be snapshotted for versioning. The PC side uses
`rsync` over an NFS share, driven by a script NAZMan generates for you — there is
nothing to install or configure on the server beyond creating the entry.

> **Info:** This is for backing up *files from a PC*. To protect whole datasets
> onto a separate disk, see [Set Up NAS Backups](backup) instead.

## Before you start

- A pool with space for the backups (see [Set Up a Pool](pools)).
- The **NFS server installed** — if not, a warning card appears on the NFS page
  with an install button (see [Share Data](shares)).
- *(Recommended)* A **NAS backup set** that will cover your backup datasets, so
  the backups themselves are protected off-disk. See
  [Protect the backups](#protect-the-backups-recommended) below.

## How it works

1. You create a **PC backup entry** (a user and a machine).
2. NAZMan creates a **dataset** for that user/machine under a parent you choose,
   and an **NFS export** for it. The export is open to your network — V1 does
   not lock it to a machine's IP, so a DHCP address change never breaks a
   backup.
3. NAZMan generates a **backup script**. You hand it to the person at that PC.
4. They run it. Files are `rsync`'d over NFS into their dataset.
5. On each successful backup, NAZMan takes a **snapshot** of the dataset, giving
   you restore points. A **heartbeat** reports the last backup time to this page.

## Create a PC backup entry

Open the **PC Backups** page and click **Add PC Backup**. Fill in the dialog:

| Field | What to set |
|---|---|
| **User** | The user this backup belongs to, e.g. `alice`. Used to group datasets. |
| **PC label** | A short machine name, e.g. `laptop`. |
| **Name** | A label for the entry, e.g. `alice-laptop`. Left blank it defaults to `user-pc`. |
| **Parent dataset** | The dataset the new backup dataset hangs off, e.g. `tank/userbackups`. NAZMan creates `<parent>/<user>/<pc-label>` (and the parent too, if missing). |
| **Snapshot on finish** | Left **on** by default — takes a snapshot after each successful backup. |
| **Snapshots to keep** | Retention: how many snapshots to keep, e.g. `72`. |

Click **Create**. NAZMan creates the dataset and the NFS export.

> **Tip:** A user with two machines gets two entries (and two datasets). The
> user level groups them: `tank/userbackups/alice/laptop` and
> `tank/userbackups/alice/desktop`.

## Get the backup script

After creating the entry, click **Download script** and give the file to the
person at that PC. The script has the server, share path and a secret token
already filled in. They follow the **Back Up Your PC** guide — a standalone page
at [`/pc-backup-guide`](/pc-backup-guide) that needs no NAZMan login — to run
it. Share that URL with them.

> **Info:** The script is per-entry. Each machine gets its own copy; the token
> ties it to that entry's heartbeat and snapshot settings.

> **Tip:** Deleting an entry removes it and its NFS export, but keeps the
> dataset and its backups — unless you tick the destructive option, which
> destroys the dataset and everything in it.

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
   snapshots with no changes.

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

A stale heartbeat usually means the machine is off or the network changed. The
PC-side script reports its own history with `--status`.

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
| Share not reachable from the PC | The export shows **Shared** on the [NFS](shares) page; the PC is on the same network as the server and can reach it. |
| Permission denied on the share | The dataset exists and is exported; every client writes as the shared anonymous user (`nfsanon`), so this usually means the export is missing, not a UID mismatch. |
| Heartbeat never appears | The script's token matches the entry; the PC can reach the NAZMan URL; run the script once manually and watch for errors. |
| Backup stops after a network change | The export is not IP-locked, so only reachability matters: the PC must be able to reach the server's address again (different subnet, VPN off, etc.). |

The PC-side walkthrough lives at the standalone page
[Back Up Your PC](/pc-backup-guide) — share that URL with the person at the PC.