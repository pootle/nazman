import json

import pytest
from unittest.mock import patch, AsyncMock

from nazman.utils.temperature import parse_smart_temperature, read_disk_temperature


def test_parse_ata_temperature():
    data = {
        "ata_smart_attributes": {
            "table": [
                {"name": "Power_On_Hours", "value": 100},
                {"name": "Temperature_Celsius", "value": 34},
            ]
        }
    }
    assert parse_smart_temperature(data) == 34


def test_parse_nvme_temperature():
    data = {"nvme_smart_health_information_log": {"temperature": 41}}
    assert parse_smart_temperature(data) == 41


def test_parse_no_temperature():
    assert parse_smart_temperature({}) is None
    assert parse_smart_temperature({"ata_smart_attributes": {"table": []}}) is None


def test_parse_bad_value():
    data = {"ata_smart_attributes": {"table": [{"name": "Temperature_Celsius", "value": "x"}]}}
    assert parse_smart_temperature(data) is None


@pytest.mark.asyncio
async def test_read_disk_temperature_ok():
    report = json.dumps({"nvme_smart_health_information_log": {"temperature": 41}})
    with patch("nazman.utils.temperature.run_command",
               new=AsyncMock(return_value=(report, "", 0))):
        assert await read_disk_temperature("/dev/nvme0") == 41


@pytest.mark.asyncio
async def test_read_disk_temperature_uses_smartctl_json():
    mock = AsyncMock(return_value=("", "", 0))
    with patch("nazman.utils.temperature.run_command", mock):
        await read_disk_temperature("/dev/sda")
    cmd = mock.call_args[0][0]
    assert cmd == ["smartctl", "-a", "-j", "/dev/sda"]
    assert mock.call_args[1]["category"] == "smartctl"


@pytest.mark.asyncio
async def test_read_disk_temperature_failure_returns_none():
    with patch("nazman.utils.temperature.run_command",
               new=AsyncMock(return_value=("", "smartctl: No such file", 127))):
        assert await read_disk_temperature("/dev/sda") is None


@pytest.mark.asyncio
async def test_read_disk_temperature_parses_report_despite_nonzero_rc():
    """smartctl exits non-zero with a full report when SMART health fails."""
    report = json.dumps({
        "smart_status": {"passed": False},
        "ata_smart_attributes": {"table": [{"name": "Temperature_Celsius", "value": 51}]},
    })
    with patch("nazman.utils.temperature.run_command",
               new=AsyncMock(return_value=(report, "", 4))):
        assert await read_disk_temperature("/dev/sda") == 51


@pytest.mark.asyncio
async def test_read_disk_temperature_invalid_json_returns_none():
    with patch("nazman.utils.temperature.run_command",
               new=AsyncMock(return_value=("not json", "", 0))):
        assert await read_disk_temperature("/dev/sda") is None


@pytest.mark.asyncio
async def test_read_disk_temperature_bad_path_returns_none():
    with patch("nazman.utils.temperature.run_command", new=AsyncMock()) as mock:
        assert await read_disk_temperature("sda") is None
    mock.assert_not_awaited()