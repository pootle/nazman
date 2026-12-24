"""SSH access for Linux PC backups.

Every PC has its own key on one shared account.  ``rrsync`` pins each key to
that PC's folder, so a key gives no shell and no sight of anyone else's files.
The key file belongs to root, so the account cannot loosen its own limits.
"""

import os
import re
import shlex
from pathlib import Path
from typing import Iterable, List, Tuple

from .commands import run_command
from .exceptions import NAZManError, ValidationError
from .provisioning import _ensure_mounted

SSH_USER = "nazman-backup"
SSH_HOME = "/var/lib/nazman-backup"
RRSYNC = "/usr/bin/rrsync"
HOST_KEY_DIR = "/etc/ssh"

_KEY_RE = re.compile(r"^ssh-ed25519 (AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43})(?: |$)")


def parse_public_key(text: str) -> str:
    """The bare ``ssh-ed25519 <key>``; anything else is refused."""
    match = _KEY_RE.match((text or "").strip())
    if not match or "\n" in text.strip():
        raise ValidationError("Not a valid ssh-ed25519 public key")
    return f"ssh-ed25519 {match.group(1)}"


def require_server() -> None:
    if not os.path.exists(RRSYNC) or not os.path.exists("/usr/sbin/sshd"):
        raise NAZManError(
            "Linux PC backups need rsync and the SSH server: "
            "sudo apt install -y rsync openssh-server"
        )


def host_keys() -> List[str]:
    """This server's public host keys, so a PC can recognise it."""
    keys = []
    for path in sorted(Path(HOST_KEY_DIR).glob("ssh_host_*_key.pub")):
        fields = path.read_text().split()
        if len(fields) >= 2:
            keys.append(f"{fields[0]} {fields[1]}")
    return keys


def authorized_line(entry_id: int, folder: str, public_key: str) -> str:
    # -munge disarms symlinks on arrival, so one cannot lead out of the folder.
    # rrsync's lock is per account, which would let one PC block all the others.
    command = f"{RRSYNC} -munge -no-lock {shlex.quote(folder)}"
    escaped = command.replace("\\", "\\\\").replace('"', '\\"')
    return f'restrict,command="{escaped}" {public_key} nazman-pc-{entry_id}'


async def ensure_account() -> None:
    _, _, rc = await run_command(["getent", "passwd", SSH_USER], timeout=10, check=False)
    if rc != 0:
        await run_command(
            ["useradd", "-r", "-U", "-M", "-d", SSH_HOME, "-s", "/bin/sh",
             # '*' rather than '!': no password login, but sshd still allows keys.
             "-p", "*", SSH_USER],
            timeout=30,
        )


async def prepare_folder(dataset: str) -> str:
    """Give the backup account sole use of the dataset; returns its path."""
    folder = await _ensure_mounted(dataset)
    owner, _, _ = await run_command(["stat", "-c", "%U", folder], timeout=10, check=False)
    if owner.strip() != SSH_USER:
        await run_command(
            ["chown", "-R", f"{SSH_USER}:{SSH_USER}", folder],
            timeout=3600, op="write", category="pc-backup",
        )
    await run_command(["chmod", "700", folder], timeout=30, op="write", category="pc-backup")
    return folder


def write_authorized_keys(entries: Iterable[Tuple[int, str, str]], home: str = SSH_HOME) -> None:
    """Replace the key file with ``(entry id, folder, public key)`` rows."""
    ssh_dir = Path(home) / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o755)
    os.chmod(ssh_dir, 0o755)
    target = ssh_dir / "authorized_keys"
    tmp = ssh_dir / "authorized_keys.tmp"
    tmp.write_text("".join(authorized_line(*entry) + "\n" for entry in entries))
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
