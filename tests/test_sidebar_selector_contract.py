"""侧栏选择器契约：DOM 生成 `.sb-item`，所有消费方必须同步。

2026-11-29 对抗性审查发现：Sidebar.render() 生成 sb-item，
但点击处理与快捷键仍监听 nav-item，导致面板切换在真实 UI 中失效。
浏览器 e2e 覆盖点击；本判据防止选择器在其它入口再次漂移。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_js_has_no_stale_nav_item_selector():
    offenders = []
    for path in (ROOT / "static/js").rglob("*.js"):
        if ".nav-item" in path.read_text(encoding="utf-8", errors="ignore"):
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"仍在使用不存在的 .nav-item 选择器：{offenders}"


def test_sidebar_renders_and_binds_same_selector():
    source = (ROOT / "static/js/components/Sidebar.js").read_text(encoding="utf-8")
    assert "div.className = 'sb-item'" in source
    assert "closest('.sb-item')" in source
