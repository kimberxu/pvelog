"""老 CPU 兼容补丁：绕开 langchain-core 的原生 UUIDv7 生成器。

问题
----
langgraph 1.2.x / langchain-core 1.x 在 ``Pregel.ainvoke()`` 的
``CallbackManager.on_chain_start`` 里调用 ``uuid7()`` 生成 run_id，最终落到
``uuid_utils`` 的 Rust 扩展 ``_uuid7_int()``。该扩展在缺少 SSE4.2 / POPCNT 等
x86-64-v2 指令的老 CPU（例如 Intel Atom D2550，仅 SSE2/SSE3/SSSE3）上会触发
SIGILL，直接杀死整个 uvicorn 进程，Python 层的 try/except 无法捕获。

现象：容器启动、DB、healthcheck 全部正常，只有定时巡检第一次调用
``analyzer.ainvoke()`` 时必崩并 exit 132；批次未提交导致无限「重启→重试→再崩」。

处理
----
run_id 只是链路追踪用的唯一标识，LangChain 并不要求它时间有序。这里把
langchain-core 使用的 uuid7 换成标准库 ``uuid.uuid4``（CPython + os.urandom，
无 SIMD 要求），分析逻辑与报告内容完全不受影响。

用法
----
本模块 **导入即生效**：``import core.compat_uuid`` 即可；也可以直接挂载为容器内的
``sitecustomize.py``，用于不重建镜像的临时止血（镜像默认不挂载源码）。
"""
from __future__ import annotations

import logging
import uuid as _stdlib_uuid
from typing import Any, List

logger = logging.getLogger(__name__)


def safe_run_id(*_args: Any, **_kwargs: Any) -> _stdlib_uuid.UUID:
    """替代 uuid7：忽略可选的时间参数，只保证返回唯一的 UUID。"""
    return _stdlib_uuid.uuid4()


def apply_uuid7_patch() -> bool:
    """把 langchain-core 链路上的 uuid7 引用全部换成 :func:`safe_run_id`。

    返回是否至少打上了一个补丁。任何导入失败都只记 debug 日志，绝不阻塞启动，
    以便未来依赖版本变化时本模块仍可安全导入。
    """
    patched: List[str] = []

    try:
        # manager.py 用 `from langchain_core.utils.uuid import uuid7` 直接绑定了
        # 函数引用，因此必须 patch 它的模块级名字；只改 utils.uuid 是无效的。
        import langchain_core.callbacks.manager as _manager

        _manager.uuid7 = safe_run_id
        patched.append("callbacks.manager")
    except Exception as exc:  # noqa: BLE001 - 兼容不同 langchain-core 版本
        logger.debug("uuid7 patch: callbacks.manager unavailable: %s", exc)

    try:
        import langchain_core.utils.uuid as _lc_uuid

        _lc_uuid.uuid7 = safe_run_id
        # utils/uuid.py 也把 compat.uuid7 直接绑定成模块级别名，一并对齐。
        if hasattr(_lc_uuid, "_uuid_utils_uuid7"):
            _lc_uuid._uuid_utils_uuid7 = safe_run_id
        patched.append("utils.uuid")
    except Exception as exc:  # noqa: BLE001
        logger.debug("uuid7 patch: langchain_core.utils.uuid unavailable: %s", exc)

    try:
        import uuid_utils.compat as _compat

        _compat.uuid7 = safe_run_id
        patched.append("uuid_utils.compat")
    except Exception as exc:  # noqa: BLE001
        logger.debug("uuid7 patch: uuid_utils.compat unavailable: %s", exc)

    if patched:
        logger.info("[Compat] uuid7 -> uuid4 patch applied: %s", ", ".join(patched))
    return bool(patched)


apply_uuid7_patch()
