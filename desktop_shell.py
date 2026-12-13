# -*- coding: utf-8 -*-
"""WorkHub 交互式桌面壳：基于 Edge WebView2 (Chromium 159)、支持 125%+ HiDPI、置底、无边框并贴合 Seelen UI。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

if sys.stdout is None:
    sys.stdout = open(os.devnull, 'w', encoding='utf-8')
if sys.stderr is None:
    sys.stderr = open(os.devnull, 'w', encoding='utf-8')

HERE = Path(__file__).resolve().parent
LOG_FILE = HERE / 'desktop_shell.log'
PID_FILE = HERE / 'desktop_shell.pid'
ICO_FILE = HERE / 'workhub.ico'
PROFILE_DIR = HERE / '.desktop-wv2-profile'
TARGET_URL = 'http://127.0.0.1:9000/?desktop=1'
WINDOW_TITLE = 'WorkHubDesktopShell'


def _enable_per_monitor_dpi() -> str:
    """在导入 pywebview 前启用 Per-Monitor DPI Aware V2，确保 125%/150% 高分屏字体清晰。"""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (HANDLE)-4
        ctypes.windll.user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        ctypes.windll.user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return 'PER_MONITOR_AWARE_V2'
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return 'SHCORE_PER_MONITOR'
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return 'SYSTEM_AWARE'
    except Exception:
        return 'UNAWARE'


_DPI_MODE = _enable_per_monitor_dpi()

# 禁用 DirectComposition 独立硬件翻转平面，防止 280Hz 高刷屏与 Seelen 透明层叠加 MPO 频闪
os.environ.setdefault('WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS', '--disable-direct-composition')

import webview  # noqa: E402

user32 = ctypes.windll.user32
LRESULT = ctypes.c_ssize_t
LONG_PTR = ctypes.c_ssize_t

user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND

user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL

user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = LONG_PTR

user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, LONG_PTR]
user32.SetWindowLongPtrW.restype = LONG_PTR

user32.CallWindowProcW.argtypes = [
    ctypes.c_void_p,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.CallWindowProcW.restype = LRESULT

user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL

user32.SystemParametersInfoW.argtypes = [
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    wintypes.UINT,
]
user32.SystemParametersInfoW.restype = wintypes.BOOL

user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL

user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL

user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND

user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int

user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT

user32.GetDpiForSystem.argtypes = []
user32.GetDpiForSystem.restype = wintypes.UINT

user32.GetDpiForWindow.argtypes = [wintypes.HWND]
user32.GetDpiForWindow.restype = wintypes.UINT

SPI_GETWORKAREA = 0x0030
GWL_EXSTYLE = -20
GWLP_HWNDPARENT = -8
GWLP_WNDPROC = -4
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000

WM_ERASEBKGND = 0x0014
WM_WINDOWPOSCHANGING = 0x0046
WM_SYSCOMMAND = 0x0112
SC_MINIMIZE = 0xF020
GW_HWNDNEXT = 2
GW_OWNER = 4
WM_TASKBAR_CREATED = int(user32.RegisterWindowMessageW('TaskbarCreated') or 0)

_SHELL_BG_CLASSES = frozenset((
    '',
    'Progman',
    'WorkerW',
    'Shell_TrayWnd',
    'Shell_SecondaryTrayWnd',
    'DummyDWMListenerWindow',
    'EdgeUiInputTopWndClass',
    'Windows.UI.Core.CoreWindow',
))

HWND_BOTTOM = 1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SW_SHOW = 5
SW_RESTORE = 9

WNDPROC_TYPE = ctypes.WINFUNCTYPE(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class _WINDOWPOS(ctypes.Structure):
    _fields_ = [
        ('hwnd', wintypes.HWND),
        ('hwndInsertAfter', wintypes.HWND),
        ('x', ctypes.c_int),
        ('y', ctypes.c_int),
        ('cx', ctypes.c_int),
        ('cy', ctypes.c_int),
        ('flags', wintypes.UINT),
    ]


# 保持全局强引用，防止 WNDPROC 回调被 GC 回收导致崩端
_HOOK_REF = None
_ORIG_WNDPROC = 0
_DESKTOP_HWND = 0
_LOCK_ZORDER = False
_ALLOW_ZORDER_NOW = False


def _log(msg: str) -> None:
    try:
        with LOG_FILE.open('a', encoding='utf-8') as f:
            f.write(f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {msg}\n')
    except Exception:
        pass


def _wait_workhub(timeout_sec: float = 10.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            socket.create_connection(('127.0.0.1', 9000), timeout=0.35).close()
            return True
        except OSError:
            time.sleep(0.25)
    return False


def _get_workarea_phys() -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        w = max(400, int(rect.right - rect.left))
        h = max(300, int(rect.bottom - rect.top))
        return int(rect.left), int(rect.top), w, h
    return 0, 32, 2048, 1120


def _get_dpi_scale(hwnd: int = 0) -> float:
    try:
        dpi = user32.GetDpiForWindow(hwnd) if hwnd else user32.GetDpiForSystem()
        if dpi and dpi >= 96:
            return dpi / 96.0
    except Exception:
        pass
    return 1.0


def _fit_and_bottom(hwnd: int, frame_changed: bool = False) -> None:
    global _ALLOW_ZORDER_NOW
    if not hwnd or not user32.IsWindow(hwnd):
        return
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    x, y, w, h = _get_workarea_phys()
    flags = SWP_NOACTIVATE | (SWP_FRAMECHANGED if frame_changed else 0)
    _ALLOW_ZORDER_NOW = True
    try:
        user32.SetWindowPos(
            hwnd,
            wintypes.HWND(HWND_BOTTOM),
            x, y, w, h,
            flags,
        )
    finally:
        _ALLOW_ZORDER_NOW = False


def _desktop_wndproc(hwnd, msg, wparam, lparam):
    try:
        if msg == WM_ERASEBKGND:
            return 1
        if WM_TASKBAR_CREATED and msg == WM_TASKBAR_CREATED:
            threading.Timer(1.0, _ensure_desktop_owner, args=(int(hwnd),)).start()
        if msg == WM_WINDOWPOSCHANGING and lparam:
            wp = _WINDOWPOS.from_address(int(lparam))
            if _LOCK_ZORDER and not _ALLOW_ZORDER_NOW:
                wp.flags |= SWP_NOZORDER
            elif (wp.flags & SWP_NOZORDER) == 0:
                wp.hwndInsertAfter = wintypes.HWND(HWND_BOTTOM)
        elif msg == WM_SYSCOMMAND and (int(wparam) & 0xFFF0) == SC_MINIMIZE:
            return 0
    except Exception:
        pass
    return user32.CallWindowProcW(ctypes.c_void_p(_ORIG_WNDPROC), hwnd, msg, wparam, lparam)


def _install_subclass(hwnd: int) -> None:
    global _HOOK_REF, _ORIG_WNDPROC, _DESKTOP_HWND
    if _ORIG_WNDPROC and _DESKTOP_HWND == hwnd:
        return
    _HOOK_REF = WNDPROC_TYPE(_desktop_wndproc)
    proc_ptr = ctypes.cast(_HOOK_REF, ctypes.c_void_p).value or 0
    prev = user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, LONG_PTR(proc_ptr))
    if prev:
        _ORIG_WNDPROC = int(prev)
        _DESKTOP_HWND = hwnd


def _has_normal_window_below(hwnd: int) -> bool:
    cur = hwnd
    buf = ctypes.create_unicode_buffer(256)
    for _ in range(200):
        nxt = int(user32.GetWindow(cur, GW_HWNDNEXT) or 0)
        if not nxt:
            return False
        cur = nxt
        if not user32.IsWindowVisible(nxt):
            continue
        ex_style = int(user32.GetWindowLongPtrW(nxt, GWL_EXSTYLE))
        if ex_style & WS_EX_TOOLWINDOW:
            continue
        cls_len = user32.GetClassNameW(nxt, buf, 256)
        cls = buf.value[:cls_len] if cls_len > 0 else ''
        if cls in _SHELL_BG_CLASSES:
            continue
        return True
    return False


def _ensure_desktop_owner(hwnd: int) -> int:
    if not hwnd or not user32.IsWindow(hwnd):
        return 0
    desktop_host = _find_desktop_host_hwnd()
    cur_owner = int(user32.GetWindow(hwnd, GW_OWNER) or 0)
    if desktop_host and cur_owner != desktop_host:
        user32.SetWindowLongPtrW(hwnd, GWLP_HWNDPARENT, LONG_PTR(desktop_host))
        _log(f'Re-attached WorkHubDesktopShell owner: 0x{cur_owner:x} -> 0x{desktop_host:x}')
        _fit_and_bottom(hwnd, frame_changed=True)
    return desktop_host


def _keeper_loop(hwnd: int) -> None:
    last_wa = _get_workarea_phys()
    while user32.IsWindow(hwnd):
        try:
            _ensure_desktop_owner(hwnd)
            if not user32.IsWindowVisible(hwnd):
                user32.ShowWindow(hwnd, SW_SHOW)
                _fit_and_bottom(hwnd, frame_changed=False)
            wa = _get_workarea_phys()
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            cur = (int(rect.left), int(rect.top), int(rect.right - rect.left), int(rect.bottom - rect.top))
            if user32.IsIconic(hwnd) or cur != wa or wa != last_wa or _has_normal_window_below(hwnd):
                _fit_and_bottom(hwnd, frame_changed=False)
                last_wa = wa
        except Exception:
            pass
        time.sleep(2.0)


def _find_desktop_host_hwnd() -> int:
    progman = int(user32.FindWindowW('Progman', None) or 0)
    if progman and user32.FindWindowExW(progman, None, 'SHELLDLL_DefView', None):
        return progman
    found = [0]

    def _cb(top_hwnd, _lp):
        if user32.FindWindowExW(top_hwnd, None, 'SHELLDLL_DefView', None):
            found[0] = int(top_hwnd)
            return False
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found[0] or progman


def _attach_desktop_layer(win) -> None:
    deadline = time.time() + 12.0
    hwnd = 0
    while time.time() < deadline:
        hwnd = int(user32.FindWindowW(None, WINDOW_TITLE) or 0)
        if hwnd:
            break
        time.sleep(0.1)

    if not hwnd:
        _log('WorkHubDesktopShell hwnd not found within timeout.')
        return

    try:
        ex_style = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))
        new_ex = (ex_style & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW
        if new_ex != ex_style:
            user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, LONG_PTR(new_ex))

        desktop_host = _find_desktop_host_hwnd()
        if desktop_host:
            user32.SetWindowLongPtrW(hwnd, GWLP_HWNDPARENT, LONG_PTR(desktop_host))

        _install_subclass(hwnd)
        _fit_and_bottom(hwnd, frame_changed=(new_ex != ex_style))
        global _LOCK_ZORDER
        _LOCK_ZORDER = True

        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        dpi = user32.GetDpiForWindow(hwnd)
        wa = _get_workarea_phys()
        _log(
            f'WorkHubDesktopShell attached edgechromium hwnd=0x{hwnd:x} owner=0x{desktop_host:x} zorder_locked={_LOCK_ZORDER} dpi_mode={_DPI_MODE} '
            f'dpi={dpi} ({dpi / 96.0:.2f}x) workarea={wa} rect=({rect.left},{rect.top},{rect.right - rect.left},{rect.bottom - rect.top})'
        )
        t = threading.Thread(target=_keeper_loop, args=(hwnd,), daemon=True)
        t.start()
    except Exception:
        _log(f'_attach_desktop_layer error:\n{traceback.format_exc()}')


def main() -> int:
    try:
        existing = user32.FindWindowW(None, WINDOW_TITLE)
        if existing:
            _log('WorkHubDesktopShell already exists, skipping duplicate start.')
            return 0
    except Exception:
        pass

    PID_FILE.write_text(str(os.getpid()), encoding='utf-8')
    _wait_workhub(10.0)

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    wa_x, wa_y, wa_w, wa_h = _get_workarea_phys()
    scale = _get_dpi_scale()
    log_x = round(wa_x / scale)
    log_y = round(wa_y / scale)
    log_w = max(400, round(wa_w / scale))
    log_h = max(300, round(wa_h / scale))

    _log(
        f'Starting Edge WebView2 shell pid={os.getpid()} dpi_mode={_DPI_MODE} '
        f'scale={scale:.2f} phys=({wa_x},{wa_y},{wa_w},{wa_h}) logical=({log_x},{log_y},{log_w},{log_h})'
    )

    win = webview.create_window(
        WINDOW_TITLE,
        TARGET_URL,
        x=log_x,
        y=log_y,
        width=log_w,
        height=log_h,
        frameless=True,
        easy_drag=False,
        resizable=False,
        on_top=False,
        shadow=False,
        background_color='#f1f4f9',
    )
    webview.start(
        func=_attach_desktop_layer,
        args=(win,),
        gui='edgechromium',
        private_mode=False,
        storage_path=str(PROFILE_DIR),
        icon=str(ICO_FILE) if ICO_FILE.is_file() else None,
    )
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        _log(traceback.format_exc())
        sys.exit(1)
