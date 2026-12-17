"""Windows 浮窗层级检查，所有坐标都使用原生窗口坐标。"""

import ctypes
import sys
from ctypes import wintypes as wt


GA_ROOT = 2
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x0008
DWMWA_CLOAKED = 14
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32")
    _user32.GetWindowRect.argtypes = (wt.HWND, ctypes.POINTER(wt.RECT))
    _user32.WindowFromPoint.argtypes = (wt.POINT,)
    _user32.WindowFromPoint.restype = wt.HWND
    _user32.GetAncestor.argtypes = (wt.HWND, wt.UINT)
    _user32.GetAncestor.restype = wt.HWND
    _user32.GetWindowLongW.argtypes = (wt.HWND, ctypes.c_int)
    _user32.SetWindowPos.argtypes = (
        wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT,
    )
    _dwm = ctypes.WinDLL("dwmapi")
    _dwm.DwmGetWindowAttribute.argtypes = (
        wt.HWND, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.DWORD,
    )
else:
    _user32 = _dwm = None


def ensure_topmost(hwnd: int) -> None:
    """WinUI 窗口可能让置顶标志与实际层级不一致，按遮挡情况恢复。"""
    if _user32 is None:
        return
    rect = wt.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return
    center = wt.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    hit = _user32.WindowFromPoint(center)
    if not hit:
        return
    # 命中的可能是应用的子控件。浮窗自身或其他置顶窗口在前时无需重排。
    front = _user32.GetAncestor(hit, GA_ROOT)
    if not front or _user32.GetWindowLongW(front, GWL_EXSTYLE) & WS_EX_TOPMOST:
        return

    # 系统暂时隐藏的窗口（例如在其他虚拟桌面上）不参与恢复。
    cloaked = wt.DWORD()
    result = _dwm.DwmGetWindowAttribute(
        hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
    )
    if result != 0 or cloaked.value:
        return
    _user32.SetWindowPos(
        hwnd, HWND_TOPMOST, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER,
    )
