"""hero 渲染链路的守护测试。

2026-12-05 事故：``_make_render`` 里的重画兜底引用了未定义的 ``budget``，
触发 NameError，又被 ``render_hero_block`` 的 ``except Exception: return b""``
静默吞掉 —— 表现成「模型没出图」，连烧 3 轮几十张图、4 个版式全 0 张才发现。

这里锁两件事：
1. ``_make_render`` 必须自己解析 ``budget``，不能依赖外层未定义变量（AST 级守护）；
2. ``render_hero_block`` 遇到异常必须往 ai_notes 留痕，不能再静默返回空。
"""

from __future__ import annotations

import ast
from pathlib import Path

from wh_local.modules.product_processing.domain.marketing_pipeline import (
    plan_for,
    render_hero_block,
)

_SERVICE_SOURCE = (
    Path(__file__).resolve().parents[1]
    / "wh_local"
    / "modules"
    / "product_processing"
    / "service.py"
)


def _find_function(tree: ast.AST, name: str) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


def test_make_render_defines_its_own_budget() -> None:
    """``_make_render`` 必须自己给 budget 赋值。

    只要出现「读 budget 但本函数内没有赋值/入参」，就说明又在依赖外层变量，
    运行期会变成 NameError。
    """
    tree = ast.parse(_SERVICE_SOURCE.read_text(encoding="utf-8"))
    fn = _find_function(tree, "_make_render")

    bound = {arg.arg for arg in fn.args.args + fn.args.kwonlyargs}
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)

    loads = [
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Name)
        and node.id == "budget"
        and isinstance(node.ctx, ast.Load)
    ]
    assert loads, "重画兜底的配额判断不见了？确认改动是否把 budget 逻辑删掉"
    assert "budget" in bound, (
        f"_make_render 读取了未定义的 budget（行 {loads}）："
        "必须在本函数内从 pro_state['image_budget'] 解析"
    )


def test_render_hero_block_returns_render_bytes() -> None:
    plan = plan_for("headline_hero")
    assert render_hero_block(
        plan, copy=None, refs=["ref"], render=lambda *_: b"IMG"
    ) == b"IMG"


def test_render_hero_block_logs_exception_instead_of_silent_empty() -> None:
    """渲染异常必须留痕：否则代码错误会伪装成「模型没出图」。"""
    notes: list[str] = []

    def _boom(*_: object) -> bytes:
        raise NameError("name 'budget' is not defined")

    out = render_hero_block(
        plan_for("headline_hero"),
        copy=None,
        refs=["ref"],
        render=_boom,
        ai_notes=notes,
    )

    assert out == b""
    assert notes, "异常被静默吞掉了，必须往 ai_notes 写 marketing:hero-error:*"
    assert notes[0].startswith("marketing:hero-error:headline_hero:NameError:")
