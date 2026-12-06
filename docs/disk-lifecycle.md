# Test & Dispose of a Disk

How to take on a newly discovered disk (evaluate it before trusting it with
data) and how to dispose of one safely before it leaves the NAS. Both run as
background jobs you can watch from any screen.

A disk NAZMan does not recognise as part of a pool, a backup target, or the
operating system shows the role **Unknown** on the **Disks** page. Unknown
disks get two actions: **Test** and **Wipe**.

> **Warning:** Both operations are destructive — every byte of existing data
> on the disk is overwritten or erased. Never run them on a disk that is still
> holding anything you care about. NAZMan refuses to touch the OS disk or any
> disk that belongs to a pool.

## Test — is this disk worth keeping?

**Test** evaluates the disk before you take it into service:

- **Spinning disks (HDD)** get a full-surface write/verify cycle. The default
  is a thorough **2-pattern** test: the whole surface is filled with `0x55`,
  read back and verified, then filled with `0xAA` and verified again. Two
  patterns matter because a drive that fakes success (reporting writes it never
  performed) cannot pass the second pattern — the media provably changed.
  Untick **Thorough 2-pattern test** for a faster single-pattern pass.
- **SSDs and NVMe** get a SMART health check plus **lifecycle used** extraction
  (NVMe percentage-used, or the SATA wear attribute where the drive reports
  one). No surface write cycle — it completes in seconds.

A SMART check runs first in every case; its health is recorded with the
result. The verdict (**passed** / **failed** with the reason) is stored on the
disk record and shown in its details panel, along with when the test ran.

Allow roughly 4× the disk's capacity in time for a 2-pattern test at typical
sequential speeds (the dialog shows an estimate); a single pattern is about
half that.

## Wipe — prepare the disk for disposal

**Wipe** sanitises the disk so it can be safely removed or re-deployed:

- **NVMe**: `nvme format --ses=1` (the drive's own secure erase).
- **SATA SSD / HDD**: ATA Secure Erase (`hdparm --security-erase`). Drives that
  are frozen or do not support it fall back to `blkdiscard` (SSD) or a full
  zeros write (HDD), and the result says which method was used.
- After the erase, NAZMan reads a random sample of blocks — roughly one 64 KiB
  block per gigabyte — and reports the verdict:
  - **no residual data found** — every sampled block read back as zeros;
  - **residual data found** — some sampled blocks still held data, so the wipe
    may not be totally effective;
  - **unverifiable** — the disk could not be read for verification.

> **Info:** Sampled verification is best-effort. Drives keep over-provisioned
> and hidden areas that are not addressable from the host, so "no residual
> data found" means exactly that — not a cryptographic guarantee. For highly
> sensitive disposal prefer a drive whose native secure erase you can confirm.

By default a successful wipe **clears** the disk's stored test results and
lifecycle figure (the knowledge belonged to the old life of that disk); tick
**Keep knowledge & test results** to retain them.

## Watching and cancelling jobs

Tests and wipes run in the background. While one runs:

- the disk's row shows its phase and a progress bar, with a **Cancel** button;
- the global **Activity** indicator (sidebar) lists it as
  `Test sda — writing 0x55 (pass 1/2)` / `Wipe sda — erasing` and similar,
  with a link back to the **Disks** page;
- the notification journal records the outcome (passed / failed / cancelled)
  when the job finishes.

Cancelling kills the running operation at its next checkpoint; a disk left
mid-wipe simply still holds its data — run the wipe again to finish it.

## Taking a tested disk into service

After a **passed** test, the disk is ready for its new role: declare it as a
backup disk (see [Set Up NAS Backups](backup)) or partition it for use. Its test
result and lifecycle-used percentage stay on the record in the details panel.