"""``workflow_bridge.atomic_write`` 并发/瞬时故障回归测试（review round 2 发现 8）。

缺陷回顾：``atomic_write`` 的 ``os.replace`` 在 Windows 上遇到目标文件被另一
并发写入方瞬时占用时抛 ``PermissionError [WinError 5]``，无重试——两个并发
``align_tree`` 直接调用下 manifest/source-state 写盘随机失败，异常裸冲出
align_tree（HTTP 路径因单事件循环天然串行不受影响）。

修复后契约（本文件固化）：

- 分享冲突型 PermissionError（winerror 5）按有界次数重试后成功落盘；
- 非 winerror 5 的 PermissionError（POSIX/权限/目标类型问题）立即抛出，
  不被重试遮蔽；
- 重试耗尽仍失败 → 异常照抛，临时文件被清理；
- 并发同目标写入（同内容）最终收敛、无异常逃逸。

确定性注入（monkeypatch ``os.replace``）为主，压测为辅。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from scripts.core.game_adapters import workflow_bridge


def _sharing_violation() -> PermissionError:
    exc = PermissionError(13, "Access is denied")
    exc.winerror = 5  # OSError 允许属性赋值；生产代码按 getattr(winerror) 判别
    return exc


def test_transient_sharing_violation_is_retried_and_lands(tmp_path, monkeypatch):
    target = tmp_path / "out.txt"
    real_replace = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise _sharing_violation()
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    workflow_bridge.atomic_write(target, "payload\n")

    assert calls["n"] == 4
    assert target.read_text(encoding="utf-8") == "payload\n"
    assert list(tmp_path.iterdir()) == [target], "no temporary leftovers"


def test_non_sharing_permission_error_raises_immediately(tmp_path, monkeypatch):
    target = tmp_path / "out.txt"
    calls = {"n": 0}

    def refusing(src, dst):
        calls["n"] += 1
        raise PermissionError(13, "Access is denied - not a sharing violation")

    monkeypatch.setattr(os, "replace", refusing)
    with pytest.raises(PermissionError):
        workflow_bridge.atomic_write(target, "payload\n")

    assert calls["n"] == 1, "must not retry non-sharing-violation failures"
    assert list(tmp_path.iterdir()) == [], "temporary file cleaned up"


def test_persistent_sharing_violation_gives_up_after_bounded_retries(
        tmp_path, monkeypatch):
    target = tmp_path / "out.txt"
    calls = {"n": 0}

    def always_busy(src, dst):
        calls["n"] += 1
        raise _sharing_violation()

    monkeypatch.setattr(os, "replace", always_busy)
    with pytest.raises(PermissionError):
        workflow_bridge.atomic_write(target, "payload\n")

    assert calls["n"] == workflow_bridge._REPLACE_ATTEMPTS
    assert list(tmp_path.iterdir()) == [], "temporary file cleaned up"


def test_concurrent_writers_on_one_target_converge(tmp_path):
    """发现 8 的真实场景形态：并发同目标 atomic_write 不再让异常逃逸。

    写入内容在两种合法载荷间交替，最终字节必为其中之一（每次替换都是
    原子的）；修复前 Windows 上并发替换会以 PermissionError [WinError 5]
    随机失败。
    """
    target = tmp_path / "contended.txt"
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker(offset: int) -> None:
        barrier.wait()
        for index in range(25):
            try:
                workflow_bridge.atomic_write(
                    target, f"payload-{(offset + index) % 2}\n")
            except BaseException as exc:  # pragma: no cover - the assertion below
                errors.append(exc)
                return

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == [], errors
    assert target.read_text(encoding="utf-8") in {"payload-0\n", "payload-1\n"}
