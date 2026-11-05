"""老 CPU 兼容补丁（绕开原生 uuid7）的回归测试。"""
import uuid

import pytest

from core.compat_uuid import apply_uuid7_patch, safe_run_id


def test_safe_run_id_returns_stdlib_uuid_and_ignores_args():
    """替代函数必须是普通 UUID，且能吞掉 uuid7 的可选时间参数。"""
    first = safe_run_id()
    assert isinstance(first, uuid.UUID)
    second = safe_run_id(nanoseconds=123456)
    assert isinstance(second, uuid.UUID)
    assert first != second


def test_patch_replaces_callback_manager_uuid7():
    """manager.py 直接绑定了 uuid7 函数引用，必须 patch 它的模块级名字。"""
    manager = pytest.importorskip("langchain_core.callbacks.manager")

    assert apply_uuid7_patch() is True
    assert manager.uuid7 is safe_run_id

    utils_uuid = pytest.importorskip("langchain_core.utils.uuid")
    assert utils_uuid.uuid7 is safe_run_id
