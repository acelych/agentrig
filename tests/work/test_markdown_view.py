import pytest

from docs.work.markdown_view import Markdown


pytestmark = pytest.mark.unit


def test_wrapping_preserves_styled_text_and_does_not_color_the_next_row(monkeypatch):
    view = Markdown()
    monkeypatch.setattr(view.tui.THEME, "enabled", True)
    source = "先**查连接池配置和日志**，再看 `task_id`。"
    rows = view.rows(source, 15)
    assert all(view.tui.display_width(row) <= 15 for row in rows)
    assert all("\x1b[1m" in row and "\x1b[0m" in row for row in rows[:2])
    visible = "".join(view.tui.strip_ansi(row).strip() for row in rows)
    assert visible.replace(" ", "") == "先查连接池配置和日志，再看task_id。"
    assert view.excerpt(source, 50, 1) == ["先查连接池配置和日志，再看 task_id。"]


def test_code_keeps_indentation_and_literal_markup_without_color(monkeypatch):
    view = Markdown()
    monkeypatch.setattr(view.tui.THEME, "enabled", False)
    example = 'if ok:\n    print("**结果**")'
    fenced = view.rows(f"```python\n{example}\n```", 18)
    indented = view.rows('    if ok:\n        print("**结果**")', 18)
    assert fenced == indented
    assert "\n".join(fenced).replace("\n  ┊ ", "").replace("  ┃ ", "") == example


def test_comparison_remains_readable_when_columns_no_longer_fit():
    view = Markdown()
    table = "| 方案 | `task_id` | 结果 |\n|---|---|---|\n| A | 缺省 | 成功 |\n| B | 指定 | 失败 |"
    wide = [view.tui.strip_ansi(row) for row in view.rows(table, 60)]
    assert len({view.tui.display_width(row.split("│")[0]) for row in wide if "│" in row}) == 1
    narrow = [view.tui.strip_ansi(row).strip() for row in view.rows(table, 18)]
    assert narrow[-3:] == ["方案：B", "task_id：指定", "结果：失败"]
