"""diagnose_smart 设备名归一化与白名单回归测试。"""
import pytest
from pydantic import ValidationError

from core.tool_validator import DiagnoseSmartParams, validate_tool_call


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("sdc", "sdc"),
        ("/dev/sdc", "sdc"),
        (" /dev/sdc ", "sdc"),
        ("nvme0n1", "nvme0n1"),
        ("/dev/nvme0n1", "nvme0n1"),
        ("vda", "vda"),
        ("/dev/vda", "vda"),
    ],
)
def test_device_normalized_to_basename(raw, expected):
    assert DiagnoseSmartParams(device=raw).device == expected


@pytest.mark.parametrize(
    "raw",
    [
        "/dev//dev/sdc",
        "/dev/../etc/passwd",
        "/etc/sda",
        "sdc; rm -rf /",
        "sdc1",
        "/dev/",
        "",
    ],
)
def test_invalid_device_still_rejected(raw):
    """归一化不能放宽白名单：仍要挡住路径穿越与命令注入。"""
    with pytest.raises(ValidationError):
        DiagnoseSmartParams(device=raw)


def test_dispatch_payload_uses_basename():
    """agent 端会自己拼 /dev/%s，payload 里必须是 basename。"""
    parsed = validate_tool_call("diagnose_smart", {"device": "/dev/sdc"})
    assert parsed.model_dump() == {"device": "sdc"}
