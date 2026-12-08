import os
import pytest
from unittest.mock import patch, AsyncMock

from nazman.managers.smb_manager import (
    SmbManager, _MARKER_BEGIN, _MARKER_END, ANON_USER,
)

smb_manager = SmbManager()


def _write_conf(tmp_path, content="[global]\n\tworkgroup = WORKGROUP\n\tsecurity = user\n"):
    conf = tmp_path / "smb.conf"
    conf.write_text(content, encoding="utf-8")
    os.environ["NAZMAN_SMB_CONF"] = str(conf)
    return str(conf)


@pytest.fixture()
def manager(tmp_path):
    _write_conf(tmp_path)
    yield smb_manager
    os.environ.pop("NAZMAN_SMB_CONF", None)


def test_share_name_for():
    assert SmbManager.share_name_for("pool/data") == "data"
    assert SmbManager.share_name_for("pool/My Dataset") == "my_dataset"
    assert SmbManager.share_name_for("pool/root") == "root"


def test_share_name_for_pc_joins_user_and_pc():
    assert SmbManager.share_name_for_pc("alice", "laptop") == "alice_laptop"
    assert SmbManager.share_name_for_pc("Alice", "Home-PC") == "alice_home_pc"
    assert SmbManager.share_name_for_pc("bob.smith", "lenovo") == "bob_smith_lenovo"
    # Neither component is unique alone; both always contribute.
    assert SmbManager.share_name_for_pc("alice", "laptop") != \
        SmbManager.share_name_for_pc("bob", "laptop")


def test_add_share_rewrites_region_and_preserves_global(manager, tmp_path):
    conf = manager.conf_path()
    manager._rewrite_region(conf, set_block=manager._render_share_block("pool/data", False, True))

    shares = manager.list_shares(None)
    assert len(shares) == 1
    assert shares[0]["dataset_name"] == "pool/data"
    assert shares[0]["enabled"] is True
    assert shares[0]["read_only"] is False

    text = open(conf, encoding="utf-8").read()
    assert "workgroup = WORKGROUP" in text
    assert "security = user" in text
    assert text.count(_MARKER_BEGIN) == 1


def test_update_share_preserves_other_shares(manager, tmp_path):
    conf = manager.conf_path()
    manager._rewrite_region(conf, set_block=manager._render_share_block("pool/data", False, True))
    manager._rewrite_region(conf, set_block=manager._render_share_block("pool/docs", False, True))
    manager._rewrite_region(conf, set_block=manager._render_share_block("pool/data", True, True))

    shares = {s["dataset_name"]: s for s in manager.list_shares(None)}
    assert set(shares) == {"pool/data", "pool/docs"}
    assert shares["pool/data"]["read_only"] is True
    assert shares["pool/data"]["enabled"] is True


def test_disable_share(manager, tmp_path):
    conf = manager.conf_path()
    manager._rewrite_region(conf, set_block=manager._render_share_block("pool/data", False, False))
    shares = manager.list_shares(None)
    assert shares[0]["enabled"] is False
    assert shares[0]["dataset_name"] == "pool/data"


def test_delete_share(manager, tmp_path):
    conf = manager.conf_path()
    manager._rewrite_region(conf, set_block=manager._render_share_block("pool/data", False, True))
    manager._rewrite_region(conf, set_block=manager._render_share_block("pool/docs", False, True))
    manager._rewrite_region(conf, remove_dataset="pool/data")

    shares = manager.list_shares(None)
    assert [s["dataset_name"] for s in shares] == ["pool/docs"]


def test_pc_share_with_explicit_name_and_valid_users_round_trips(manager, tmp_path):
    """A PC-backup-style share survives an unrelated rewrite untouched.

    Kept shares are re-emitted verbatim (not re-rendered), so their explicit
    share name, valid users and enabled state survive a later set_share for a
    different dataset.
    """
    conf = manager.conf_path()
    pc_block = manager._render_share_block(
        "tank/userbackups/alice/laptop", False, True,
        share_name="alice_laptop", valid_users="pc-alice-laptop-a1b2c3",
    )
    manager._rewrite_region(conf, set_block=pc_block)
    manager._rewrite_region(
        conf, set_block=manager._render_share_block("tank/media", False, True)
    )

    shares = {s["name"]: s for s in manager.list_shares(None)}
    assert "alice_laptop" in shares
    assert shares["alice_laptop"]["valid_users"] == "pc-alice-laptop-a1b2c3"
    assert shares["alice_laptop"]["dataset_name"] == "tank/userbackups/alice/laptop"
    assert shares["alice_laptop"]["enabled"] is True

    text = open(conf, encoding="utf-8").read()
    assert "valid users = pc-alice-laptop-a1b2c3" in text
    assert "[alice_laptop]" in text


def test_render_share_block_omits_valid_users_when_unset():
    block = SmbManager._render_share_block("pool/data", False, True)
    assert "valid users" not in block
    block = SmbManager._render_share_block(
        "pool/data", False, True, share_name="custom", valid_users="u1 u2"
    )
    assert "[custom]" in block
    assert "valid users = u1 u2" in block


@pytest.mark.asyncio
async def test_set_share_requires_samba_installed(tmp_path):
    conf = _write_conf(tmp_path)
    manager = SmbManager()
    with patch.object(SmbManager, "is_server_present", return_value=False), \
         patch("nazman.utils.zfs_query.run_zfs",
               AsyncMock(side_effect=lambda *a, **k: ("pool/data", "", 0))):
        from nazman.utils.exceptions import SmbError
        with pytest.raises(SmbError, match="Samba is not installed"):
            await manager.set_share(None, "pool/data")


@pytest.mark.asyncio
async def test_set_share_unknown_dataset(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    with patch("nazman.utils.zfs_query.run_zfs",
               AsyncMock(side_effect=lambda *a, **k: ("", "", 1))):
        from nazman.utils.exceptions import ValidationError
        with pytest.raises(ValidationError, match="not found"):
            await manager.set_share(None, "nope/missing")


@pytest.mark.asyncio
async def test_set_share_end_to_end(tmp_path):
    conf = _write_conf(tmp_path)
    manager = SmbManager()
    os.environ["NAZMAN_SMB_CONF"] = conf

    def fake_run_zfs(*args, **kwargs):
        if args and args[0] == "list":
            return ("pool/data\n", "", 0)
        if args and args[0] == "get":
            prop = args[4]
            if prop == "mountpoint":
                return ("/pool/data\n", "", 0)
            if prop == "mounted":
                return ("yes\n", "", 0)
        return ("", "", 0)

    async def fake_cmd(cmd, timeout=None, check=None, **kw):
        # getent for the anon user present; chown/chmod/testparm/smbcontrol succeed.
        if cmd and cmd[0] == "getent":
            return (ANON_USER + "\n", "", 0)
        return ("", "", 0)

    with patch.object(SmbManager, "is_server_present", return_value=True), \
         patch("nazman.utils.zfs_query.run_zfs", side_effect=fake_run_zfs), \
         patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd), \
         patch("nazman.utils.provisioning.run_command", side_effect=fake_cmd):
        result = await manager.set_share(None, "pool/data", read_only=False, enabled=True)

    assert result["dataset_name"] == "pool/data"
    assert result["share_name"] == "data"
    assert result["enabled"] is True

    shares = manager.list_shares(None)
    assert len(shares) == 1
    assert shares[0]["dataset_name"] == "pool/data"
    os.environ.pop("NAZMAN_SMB_CONF", None)


@pytest.mark.asyncio
async def test_set_share_end_to_end_with_explicit_name_and_valid_users(tmp_path):
    conf = _write_conf(tmp_path)
    manager = SmbManager()
    os.environ["NAZMAN_SMB_CONF"] = conf

    def fake_run_zfs(*args, **kwargs):
        if args and args[0] == "list":
            return ("tank/userbackups/alice/laptop\n", "", 0)
        if args and args[0] == "get":
            prop = args[4]
            if prop == "mountpoint":
                return ("/tank/userbackups/alice/laptop\n", "", 0)
            if prop == "mounted":
                return ("yes\n", "", 0)
        return ("", "", 0)

    async def fake_cmd(cmd, timeout=None, check=None, **kw):
        if cmd and cmd[0] == "getent":
            return (ANON_USER + "\n", "", 0)
        return ("", "", 0)

    with patch.object(SmbManager, "is_server_present", return_value=True), \
         patch("nazman.utils.zfs_query.run_zfs", side_effect=fake_run_zfs), \
         patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd), \
         patch("nazman.utils.provisioning.run_command", side_effect=fake_cmd):
        result = await manager.set_share(
            None, "tank/userbackups/alice/laptop",
            share_name="alice_laptop", valid_users="pc-alice-laptop-a1b2c3",
        )

    assert result["share_name"] == "alice_laptop"

    shares = manager.list_shares(None)
    assert len(shares) == 1
    assert shares[0]["name"] == "alice_laptop"
    assert shares[0]["valid_users"] == "pc-alice-laptop-a1b2c3"
    text = open(conf, encoding="utf-8").read()
    assert "[alice_laptop]" in text
    assert "valid users = pc-alice-laptop-a1b2c3" in text
    os.environ.pop("NAZMAN_SMB_CONF", None)


@pytest.mark.asyncio
async def test_ensure_user_creates_system_user_then_sets_password(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    calls = []

    async def fake_cmd(cmd, timeout=None, check=None, **kw):
        calls.append((cmd, kw.get("input")))
        if cmd[:2] == ["getent", "passwd"]:
            return ("", "", 1)  # system user absent
        return ("", "", 0)

    with patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd):
        await manager.ensure_user("pc-alice-laptop-a1b2c3", "s3cret")

    useradd = [c for c, _ in calls if c[0] == "useradd"]
    assert len(useradd) == 1
    assert "-r" in useradd[0] and "pc-alice-laptop-a1b2c3" in useradd[0]
    smbpasswd = [(c, inp) for c, inp in calls if c[0] == "smbpasswd"]
    assert smbpasswd[0][0][:3] == ["smbpasswd", "-s", "-a"]
    assert smbpasswd[0][1] == "s3cret\ns3cret\n"


@pytest.mark.asyncio
async def test_ensure_user_skips_useradd_when_system_user_exists(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    calls = []

    async def fake_cmd(cmd, timeout=None, check=None, **kw):
        calls.append(cmd)
        return ("pc-alice-laptop-a1b2c3\n", "", 0)  # getent finds the user

    with patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd):
        await manager.ensure_user("pc-alice-laptop-a1b2c3", "s3cret")

    assert not any(c[0] == "useradd" for c in calls)
    assert any(c[0] == "smbpasswd" for c in calls)


@pytest.mark.asyncio
async def test_ensure_user_password_failure_raises(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    from nazman.utils.exceptions import SmbError

    async def fake_cmd(cmd, timeout=None, check=None, **kw):
        if cmd[0] == "getent":
            return ("", "", 0)
        if cmd[0] == "smbpasswd":
            return ("", "password too short", 1)
        return ("", "", 0)

    with patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd):
        with pytest.raises(SmbError, match="Failed to set the Samba password"):
            await manager.ensure_user("pc-x", "pw")


@pytest.mark.asyncio
async def test_delete_user_removes_samba_and_system_user(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    calls = []

    async def fake_cmd(cmd, timeout=None, check=None, **kw):
        calls.append(cmd)
        return ("", "", 0)

    with patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd):
        await manager.delete_user("pc-alice-laptop-a1b2c3")

    assert ["smbpasswd", "-x", "pc-alice-laptop-a1b2c3"] in calls
    assert ["userdel", "pc-alice-laptop-a1b2c3"] in calls


@pytest.mark.asyncio
async def test_delete_user_failure_raises(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    from nazman.utils.exceptions import SmbError

    async def fake_cmd(cmd, timeout=None, check=None, **kw):
        if cmd[0] == "smbpasswd":
            return ("", "No such user", 1)
        return ("", "", 0)

    with patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd):
        with pytest.raises(SmbError, match="Failed to remove Samba user"):
            await manager.delete_user("pc-x")


@pytest.mark.asyncio
async def test_install_server_already_installed(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    with patch.object(SmbManager, "is_server_present", return_value=True):
        result = await manager.install_server()
    assert result["installed"] is True
    assert "already installed" in result["message"]


@pytest.mark.asyncio
async def test_install_server_runs_apt_and_systemctl(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    calls = []

    async def fake_cmd(cmd, **kw):
        calls.append(cmd)
        return ("", "", 0)

    with patch.object(SmbManager, "is_server_present", side_effect=[False, True, True]), \
         patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd), \
         patch("nazman.managers.smb_manager.shutil.which", return_value="/usr/bin/apt-get"):
        result = await manager.install_server()

    assert calls[0] == ["apt-get", "update"]
    assert calls[1] == ["apt-get", "install", "-y", "samba"]
    assert ["systemctl", "enable", "smbd"] in calls
    assert ["systemctl", "start", "nmbd"] in calls
    assert result["installed"] is True
    assert "installed successfully" in result["message"]


@pytest.mark.asyncio
async def test_install_server_no_apt(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    from nazman.utils.exceptions import SmbError
    with patch.object(SmbManager, "is_server_present", return_value=False), \
         patch("nazman.managers.smb_manager.shutil.which", return_value=None):
        with pytest.raises(SmbError, match="apt-get"):
            await manager.install_server()


@pytest.mark.asyncio
async def test_install_server_apt_failure(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    from nazman.utils.exceptions import SmbError

    async def fake_cmd(cmd, **kw):
        if cmd and cmd[0] == "apt-get" and cmd[1] == "install":
            return ("", "apt error", 100)
        return ("", "", 0)

    with patch.object(SmbManager, "is_server_present", side_effect=[False, False]), \
         patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd), \
         patch("nazman.managers.smb_manager.shutil.which", return_value="/usr/bin/apt-get"):
        with pytest.raises(SmbError, match="Failed to install samba"):
            await manager.install_server()


@pytest.mark.asyncio
async def test_reload_validation_failure(tmp_path):
    _write_conf(tmp_path)
    manager = SmbManager()
    os.environ["NAZMAN_SMB_CONF"] = _write_conf(tmp_path)
    from nazman.utils.exceptions import SmbError

    async def fake_cmd(cmd, timeout=None, check=None, **kw):
        if cmd and cmd[0] == "testparm":
            return ("", "bad option", 1)
        return ("", "", 0)

    with patch("nazman.managers.smb_manager.run_command", side_effect=fake_cmd):
        with pytest.raises(SmbError, match="validation"):
            await manager._reload()