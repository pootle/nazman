from sqlalchemy import Column, Integer, String, DateTime, Boolean, BigInteger
from datetime import datetime, timezone
from ..database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PcBackupEntry(Base):
    """A PC/laptop backing up its files to a dedicated dataset.

    Each entry provisions one ZFS dataset (``<parent>/<user>/<pc>``) with its
    own network share and records the heartbeat state the client backup script
    reports back.  Linux entries use an NFS export; Windows entries use an SMB
    share restricted to a per-entry Samba account (``smb_user``/``smb_password``,
    baked into the generated script like the heartbeat token).  ZFS remains the
    source of truth for the dataset and its snapshots; only this metadata, the
    share credentials and the heartbeat live in the database.
    """
    __tablename__ = "pc_backup_entries"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    username = Column(String, nullable=False)
    pc_label = Column(String, nullable=False)
    dataset = Column(String, nullable=False, unique=True)
    parent_dataset = Column(String, nullable=False)
    platform = Column(String, nullable=False, default="linux")
    client_spec = Column(String, nullable=False, default="*")
    token = Column(String, nullable=False, unique=True, index=True)
    smb_user = Column(String, nullable=True)
    smb_password = Column(String, nullable=True)
    snapshot_on_finish = Column(Boolean, default=True)
    retention = Column(Integer, default=72)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    # Heartbeat state reported by the client script after each run.
    last_seen_at = Column(DateTime, nullable=True)
    last_bytes = Column(BigInteger, nullable=True)
    last_status = Column(String, nullable=True)
    last_error = Column(String, nullable=True)