"""股票浮窗置顶回归测试，不读取真实桌面或请求行情。"""

from unittest.mock import Mock

import pytest

from tools.stock_widget import window_order as order


WIDGET, APP, CHILD = 101, 102, 103


@pytest.fixture
def desktop(monkeypatch):
    def window_rect(hwnd, rect):
        rect._obj.left, rect._obj.top = 3658, 2023
        rect._obj.right, rect._obj.bottom = 3845, 2076
        return True

    user = Mock()
    user.GetWindowRect.side_effect = window_rect
    user.WindowFromPoint.return_value = CHILD
    user.GetAncestor.return_value = APP
    user.GetWindowLongW.side_effect = lambda hwnd, index: order.WS_EX_TOPMOST if hwnd == WIDGET else 0
    dwm = Mock()
    dwm.DwmGetWindowAttribute.return_value = 0
    monkeypatch.setattr(order, "_user32", user)
    monkeypatch.setattr(order, "_dwm", dwm)
    return user, dwm


def test_normal_app_covers_widget_despite_topmost_flag(desktop):
    user, _ = desktop
    order.ensure_topmost(WIDGET)
    center = user.WindowFromPoint.call_args.args[0]
    assert (center.x, center.y) == (3751, 2049)
    user.GetAncestor.assert_called_once_with(CHILD, order.GA_ROOT)
    user.SetWindowPos.assert_called_once_with(
        WIDGET, order.HWND_TOPMOST, 0, 0, 0, 0,
        order.SWP_NOMOVE | order.SWP_NOSIZE | order.SWP_NOACTIVATE | order.SWP_NOOWNERZORDER,
    )

    # 下一次检查已在前方，不再反复置顶。
    user.GetAncestor.return_value = WIDGET
    order.ensure_topmost(WIDGET)
    assert user.SetWindowPos.call_count == 1


def test_does_not_compete_with_topmost_app(desktop):
    user, _ = desktop
    user.GetWindowLongW.side_effect = lambda hwnd, index: order.WS_EX_TOPMOST if hwnd == APP else 0
    order.ensure_topmost(WIDGET)
    user.SetWindowPos.assert_not_called()


def test_skips_cloaked_widget(desktop):
    user, dwm = desktop

    def cloaked(hwnd, attribute, value, size):
        value._obj.value = 1
        return 0

    dwm.DwmGetWindowAttribute.side_effect = cloaked
    order.ensure_topmost(WIDGET)
    user.SetWindowPos.assert_not_called()


def test_skips_missing_hit(desktop):
    user, _ = desktop
    user.WindowFromPoint.return_value = None
    order.ensure_topmost(WIDGET)
    user.SetWindowPos.assert_not_called()


def test_checks_once_per_quote_result_without_extra_timer(monkeypatch):
    from quote_api.quote_base import DailyQuote
    from tools.stock_widget import stock_widget as ui

    app = ui.QApplication.instance() or ui.QApplication(["test", "-platform", "offscreen"])
    config = {"refresh_interval": 60, "opacity": 0.75, "font_size": 12, "position": "bottom_right"}
    monkeypatch.setattr(ui, "load_config", lambda: config)
    monkeypatch.setattr(ui.StockWidget, "_fetch", lambda self: None)
    check = Mock()
    monkeypatch.setattr(ui.StockWidget, "_check_topmost", check)
    widget = ui.StockWidget()
    try:
        assert widget.findChildren(ui.QTimer) == [widget.timer]
        assert widget.timer.interval() == 60000
        check.assert_not_called()
        corner = widget.geometry().bottomRight()
        quote = DailyQuote()
        quote.close, quote.change = 342.0, -0.4
        for count, result in enumerate((quote, None, "UNSUPPORTED"), start=1):
            widget._on_data(result)
            assert check.call_count == count
            assert widget.geometry().bottomRight() == corner
            assert app.primaryScreen().availableGeometry().contains(widget.geometry())
    finally:
        widget.close()
