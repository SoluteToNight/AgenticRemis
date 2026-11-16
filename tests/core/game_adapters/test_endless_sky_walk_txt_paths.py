"""``EndlessSkyAdapter.discover`` / ``_walk_txt_files`` 路径形态回归测试
（review round 2 发现 9 的固化）。

缺陷回顾：``_walk_txt_files`` 先对（可能相对的）``tree_root`` 做 ``rglob``、
再 ``resolve()`` 成绝对根，随后用绝对根对相对子路径做 ``relative_to``——
相对 ``source_root`` 且树内含 ``.txt`` 时抛 ``ValueError: ... is not in the
subpath of ...``，裸异常经服务层逃逸为 HTTP 500（对齐入口的 discover 根探针
先于首个 try 调用）。

修复后契约：先 resolve 根再枚举，相对根与绝对根行为一致；树内无 ``.txt``
或根不存在时维持原有“零资源/诊断”语义。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter

SOURCE_TEXT = (
    'mission "Walk"\r\n'
    '\tname "Walk root"\r\n'
)


def _make_tree(root: Path) -> Path:
    data = root / "data"
    data.mkdir(parents=True)
    (data / "walk.txt").write_text(SOURCE_TEXT, encoding="utf-8", newline="")
    return data


def test_discover_accepts_relative_root_with_txt_files(tmp_path, monkeypatch):
    data = _make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)

    discovery = EndlessSkyAdapter().discover(Path("data"), {})

    # 修复前：ValueError '...\walk.txt' is not in the subpath of '...\data'。
    assert not any(diagnostic.code == "data_root_missing"
                   for diagnostic in discovery.diagnostics)
    relatives = {resource.relative_path for resource in discovery.resources}
    assert relatives == {"walk.txt"}


def test_discover_absolute_root_unchanged(tmp_path):
    data = _make_tree(tmp_path)

    discovery = EndlessSkyAdapter().discover(data, {})

    relatives = {resource.relative_path for resource in discovery.resources}
    assert relatives == {"walk.txt"}


def test_discover_relative_root_without_txt_files_stays_quiet(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)

    discovery = EndlessSkyAdapter().discover(Path("data"), {})

    assert discovery.resources == ()
    assert any(diagnostic.code == "no_endless_sky_data"
               for diagnostic in discovery.diagnostics)


def test_walk_txt_files_relative_root_keeps_input_form(tmp_path, monkeypatch):
    """产出路径保持输入根形态（root / relative）——discover 的 relative_to
    与扫描服务的 target_root 配对都依赖这一不变量。"""
    data = _make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)

    walked = list(EndlessSkyAdapter._walk_txt_files(Path("data")))

    assert walked == [Path("data") / "walk.txt"]
    # 与输入根同形 → discover 的 relative_to 不再抛 ValueError。
    assert walked[0].relative_to(Path("data")).as_posix() == "walk.txt"


def test_walk_txt_files_missing_root_yields_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert list(EndlessSkyAdapter._walk_txt_files(Path("data"))) == []
