#!/usr/bin/env python3
"""Native Windows System Tray host for WorkHub (low-memory single pythonw process).

Hosts both the WorkHub HTTP server (127.0.0.1:9000 + SAG embed bridge 24682)
and a native Windows taskbar notification area icon via pywin32 (win32gui).

usage:
  pythonw tray.py          # silent tray resident (for Windows Startup)
  pythonw tray.py --open   # start tray (if not running) and open the WorkHub App window
"""
import ctypes
from ctypes import wintypes
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

if sys.stdout is None:
    sys.stdout = open(os.devnull, 'w', encoding='utf-8')
if sys.stderr is None:
    sys.stderr = open(os.devnull, 'w', encoding='utf-8')

import win32api
import win32con
import win32gui

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server  # noqa: E402

WM_TRAYICON = win32con.WM_USER + 20

ID_OPEN_HOME = 1001
ID_SHOW_DESKTOP_SHELL = 1002
ID_HIDE_DESKTOP_SHELL = 1003
ID_SCENE_WORK = 1041
ID_SCENE_STUDY = 1042
ID_SCENE_PLAY = 1043
ID_AUTOSTART = 1031
ID_RESTART = 1098
ID_RESTART_SHELL = 1097
ID_EXIT = 1099
ID_HOTKEY_WORKHUB = 1
ID_HOTKEY_PRIMARY_DESKTOP = 2
ID_ENTRY_BASE = 2000
ID_WF_BASE = 2500


TRAY_LOG = HERE / 'workhub_tray.log'
TRAY_UID = 1
DESKTOP_SHELL_SCRIPT = HERE / 'desktop_shell.py'
DESKTOP_SHELL_PID_FILE = HERE / 'desktop_shell.pid'


def start_desktop_shell():
    try:
        if ctypes.windll.user32.FindWindowW(None, 'WorkHubDesktopShell'):
            return
        if not DESKTOP_SHELL_SCRIPT.is_file():
            return
        no_win = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        subprocess.Popen(
            [server.PYTHONW_EXE, str(DESKTOP_SHELL_SCRIPT)],
            cwd=str(HERE),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=no_win | 0x00000200,
        )
    except Exception as e:
        _log_tray(f'start_desktop_shell error: {e!r}')


_PRIMARY_REVEAL_LOCK = threading.Lock()
_PRIMARY_MINIMIZED_HWNDS: list[int] = []
_IGNORED_REVEAL_CLASSES = frozenset({
    'Progman',
    'WorkerW',
    'Shell_TrayWnd',
    'Shell_SecondaryTrayWnd',
    'Tauri Window',
    'Windows.UI.Core.CoreWindow',
    'EdgeUiInputTopWndClass',
    'DummyDWMListenerWindow',
})
_IGNORED_REVEAL_TITLES = frozenset({
    'WorkHubDesktopShell',
    'WorkHubDesktopShell2',
    'Program Manager',
})


def _list_primary_app_windows() -> list[int]:
    """按 Z 序返回主屏（屏幕1）上当前可见、非最小化的普通顶层应用窗口句柄列表。"""
    u32 = ctypes.windll.user32
    dwm = ctypes.windll.dwmapi
    u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    u32.MonitorFromPoint.restype = wintypes.HANDLE
    u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    u32.MonitorFromWindow.restype = wintypes.HANDLE
    u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    u32.GetWindow.restype = wintypes.HWND
    dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    dwm.DwmGetWindowAttribute.restype = ctypes.c_long

    primary_hmon = int(u32.MonitorFromPoint(wintypes.POINT(0, 0), 1) or 0)
    if not primary_hmon:
        return []

    found: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lp):
        if not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
            return True
        cloaked = wintypes.DWORD(0)
        if dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
            return True
        if int(u32.MonitorFromWindow(hwnd, 2) or 0) != primary_hmon:
            return True
        if u32.GetWindow(hwnd, 4):  # GW_OWNER
            return True
        ex_style = int(u32.GetWindowLongPtrW(hwnd, -20))
        if ex_style & (0x00000080 | 0x08000000):  # WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            return True
        style = int(u32.GetWindowLongPtrW(hwnd, -16))
        if not (style & 0x00020000):  # WS_MINIMIZEBOX
            return True
        tlen = int(u32.GetWindowTextLengthW(hwnd) or 0)
        if tlen <= 0:
            return True
        tbuf = ctypes.create_unicode_buffer(tlen + 1)
        u32.GetWindowTextW(hwnd, tbuf, tlen + 1)
        title = tbuf.value or ''
        if not title or title in _IGNORED_REVEAL_TITLES:
            return True
        cbuf = ctypes.create_unicode_buffer(128)
        u32.GetClassNameW(hwnd, cbuf, 128)
        if (cbuf.value or '') in _IGNORED_REVEAL_CLASSES:
            return True
        found.append(int(hwnd))
        return True

    u32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found


def reveal_workhub_desktop(minimize_only: bool = False):
    """确保 WorkHubDesktopShell 运行，并仅对屏幕1上的普通应用窗口做最小化/恢复切换（不影响屏幕2）。"""
    need_wait = not bool(ctypes.windll.user32.FindWindowW(None, 'WorkHubDesktopShell'))
    start_desktop_shell()
    if need_wait:
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if ctypes.windll.user32.FindWindowW(None, 'WorkHubDesktopShell'):
                time.sleep(0.35)
                break
            time.sleep(0.15)
    try:
        u32 = ctypes.windll.user32
        u32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindowAsync.restype = wintypes.BOOL
        u32.IsWindow.argtypes = [wintypes.HWND]
        u32.IsWindow.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        with _PRIMARY_REVEAL_LOCK:
            targets = _list_primary_app_windows()
            if targets:
                for h in targets:
                    u32.ShowWindowAsync(wintypes.HWND(h), 6)  # SW_MINIMIZE
                _PRIMARY_MINIMIZED_HWNDS[:] = targets
            elif not minimize_only and _PRIMARY_MINIMIZED_HWNDS:
                for h in reversed(_PRIMARY_MINIMIZED_HWNDS):
                    wh = wintypes.HWND(h)
                    if u32.IsWindow(wh) and u32.IsIconic(wh):
                        u32.ShowWindowAsync(wh, 9)  # SW_RESTORE
                _PRIMARY_MINIMIZED_HWNDS.clear()
    except Exception as e:
        _log_tray(f'reveal_workhub_desktop error: {e!r}')


def stop_desktop_shell():
    try:
        hwnd = ctypes.windll.user32.FindWindowW(None, 'WorkHubDesktopShell')
        if hwnd:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        if DESKTOP_SHELL_PID_FILE.is_file():
            pid_txt = DESKTOP_SHELL_PID_FILE.read_text(encoding='utf-8').strip()
            if pid_txt.isdigit():
                server.kill_pid_if(int(pid_txt), server.PYTHON_IMAGES)  # PID 可能已被系统复用，只杀 python
    except Exception as e:
        _log_tray(f'stop_desktop_shell error: {e!r}')


def restart_desktop_shell():
    stop_desktop_shell()
    deadline = time.time() + 2.0
    while time.time() < deadline and ctypes.windll.user32.FindWindowW(None, 'WorkHubDesktopShell'):
        time.sleep(0.05)
    start_desktop_shell()


def _wait_pid_exit(pid: int, timeout: float) -> bool:
    """等待进程退出；进程不存在也算已退出。"""
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not h:
        return ctypes.get_last_error() != 5  # ACCESS_DENIED = 进程还在只是打不开，不能当已退出
    try:
        return k32.WaitForSingleObject(h, int(timeout * 1000)) == 0
    finally:
        k32.CloseHandle(h)


def _log_tray(msg: str):
    try:
        with TRAY_LOG.open('a', encoding='utf-8') as f:
            f.write(msg.rstrip() + '\n')
    except Exception:
        pass


class WorkHubTrayApp:
    def __init__(self):
        self.hinst = win32api.GetModuleHandle(None)
        self.class_name = 'WorkHubTrayWindowClass'
        self.wm_taskbar_created = win32gui.RegisterWindowMessage('TaskbarCreated')
        self.servers = None
        self.hicon = self._load_icon()
        self.nid = None

        wc = win32gui.WNDCLASS()
        wc.hInstance = self.hinst
        wc.lpszClassName = self.class_name
        wc.lpfnWndProc = self._wnd_proc
        try:
            self.class_atom = win32gui.RegisterClass(wc)
        except win32gui.error:
            self.class_atom = wc.lpszClassName

        self.hwnd = win32gui.CreateWindow(
            self.class_atom,
            'WorkHubTrayHost',
            0,
            0, 0, 0, 0,
            0, 0, self.hinst, None,
        )
        self._add_tray_icon()
        for hk_id, vk, label in (
            (ID_HOTKEY_WORKHUB, ord('W'), 'Ctrl+Alt+W'),
            (ID_HOTKEY_PRIMARY_DESKTOP, ord('D'), 'Ctrl+Alt+D'),
        ):
            try:
                if not ctypes.windll.user32.RegisterHotKey(
                    self.hwnd,
                    hk_id,
                    win32con.MOD_CONTROL | win32con.MOD_ALT,
                    vk,
                ):  # 返回 0 不抛异常：多半是热键被别的程序占了
                    _log_tray(f'RegisterHotKey {label} failed: winerr={ctypes.GetLastError()}')
            except Exception as e:
                _log_tray(f'RegisterHotKey {label} failed: {e!r}')

    def _load_icon(self):
        ico = server.WORKHUB_ICO
        if ico.is_file():
            try:
                return win32gui.LoadImage(
                    0,
                    str(ico),
                    win32con.IMAGE_ICON,
                    win32api.GetSystemMetrics(win32con.SM_CXSMICON),
                    win32api.GetSystemMetrics(win32con.SM_CYSMICON),
                    win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE,
                )
            except Exception:
                pass
        return win32gui.LoadIcon(0, win32con.IDI_APPLICATION)

    def _add_tray_icon(self):
        if not self.hwnd:
            return
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        self.nid = (self.hwnd, TRAY_UID, flags, WM_TRAYICON, self.hicon, 'WorkHub 工作台（左键打开 · 右键菜单）')
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, self.nid)
        except win32gui.error as e:
            _log_tray(f'NIM_ADD failed: {e!r}')
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, self.nid)
            except win32gui.error as e2:
                _log_tray(f'NIM_MODIFY failed: {e2!r}')

    def _remove_tray_icon(self):
        if self.nid:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, TRAY_UID))
            except Exception as e:
                _log_tray(f'NIM_DELETE failed: {e!r}')
            self.nid = None

    def _show_context_menu(self):
        menu = win32gui.CreatePopupMenu()
        self._entry_cmd_map = {}
        self._wf_cmd_map = {}
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_SHOW_DESKTOP_SHELL, '显示屏幕1 WorkHub 桌面 (Ctrl+Alt+D)')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_HIDE_DESKTOP_SHELL, '关闭 WorkHub 桌面层（显露原生壁纸）')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_OPEN_HOME, '独立窗口打开 WorkHub')
        win32gui.SetMenuDefaultItem(menu, ID_OPEN_HOME, False)
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, '')

        for idx, entry in enumerate([e for e in server.BUILTIN_ENTRIES if not e.get('external')][:8]):
            cid = ID_ENTRY_BASE + idx
            self._entry_cmd_map[cid] = entry['id']
            win32gui.AppendMenu(menu, win32con.MF_STRING, cid, entry['name'])

        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, '')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_SCENE_WORK, '切换场景：研发工作')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_SCENE_STUDY, '切换场景：研究学习')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_SCENE_PLAY, '切换场景：娱乐放松')

        if server.WORKFLOWS:
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, '')
            for idx, wf in enumerate(server.WORKFLOWS[:6]):
                cid = ID_WF_BASE + idx
                self._wf_cmd_map[cid] = wf['id']
                win32gui.AppendMenu(menu, win32con.MF_STRING, cid, f"一键启动：{wf['name']}")

        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, '')
        autostart_flags = win32con.MF_STRING | (
            win32con.MF_CHECKED if server.get_autostart_enabled() else win32con.MF_UNCHECKED
        )
        win32gui.AppendMenu(menu, autostart_flags, ID_AUTOSTART, '开机自动启动')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_RESTART, '重启 WorkHub（极速重载服务，保留桌面层）')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_RESTART_SHELL, '重启桌面层（冷启动 WebView2）')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_EXIT, '退出 WorkHub')

        pos = win32gui.GetCursorPos()
        win32gui.SetForegroundWindow(self.hwnd)
        win32gui.TrackPopupMenu(
            menu,
            win32con.TPM_LEFTALIGN | win32con.TPM_BOTTOMALIGN | win32con.TPM_RIGHTBUTTON,
            pos[0], pos[1], 0, self.hwnd, None,
        )
        win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
        win32gui.DestroyMenu(menu)

    def _on_command(self, cmd_id: int):
        if cmd_id == ID_SHOW_DESKTOP_SHELL:
            threading.Thread(target=reveal_workhub_desktop, kwargs={'minimize_only': True}, daemon=True).start()
        elif cmd_id == ID_HIDE_DESKTOP_SHELL:
            threading.Thread(target=stop_desktop_shell, daemon=True).start()
        elif cmd_id == ID_OPEN_HOME:
            server.open_app_window()
        elif cmd_id in getattr(self, '_entry_cmd_map', {}):
            server.open_app_window('open=' + self._entry_cmd_map[cmd_id])
        elif cmd_id in getattr(self, '_wf_cmd_map', {}):
            server.open_app_window('wf=' + self._wf_cmd_map[cmd_id])
        elif cmd_id == ID_SCENE_WORK:
            server.open_app_window('scene=work')
        elif cmd_id == ID_SCENE_STUDY:
            server.open_app_window('scene=study')
        elif cmd_id == ID_SCENE_PLAY:
            server.open_app_window('scene=play')
        elif cmd_id == ID_AUTOSTART:
            try:
                server.set_autostart_enabled(not server.get_autostart_enabled())
            except Exception:
                pass
        elif cmd_id == ID_RESTART:
            server.restart_workhub()
        elif cmd_id == ID_RESTART_SHELL:
            threading.Thread(target=restart_desktop_shell, daemon=True).start()
        elif cmd_id == ID_EXIT:
            win32gui.DestroyWindow(self.hwnd)

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == self.wm_taskbar_created:
            self._add_tray_icon()
            return 0
        if msg == WM_TRAYICON:
            if lparam in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
                server.open_app_window()
            elif lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                self._show_context_menu()
            return 0
        if msg == win32con.WM_HOTKEY and wparam in (ID_HOTKEY_WORKHUB, ID_HOTKEY_PRIMARY_DESKTOP):
            threading.Thread(target=reveal_workhub_desktop, daemon=True).start()
            return 0
        if msg == win32con.WM_COMMAND:
            cmd_id = win32api.LOWORD(wparam)
            self._on_command(cmd_id)
            return 0
        if msg == win32con.WM_CLOSE:
            win32gui.DestroyWindow(hwnd)
            return 0
        if msg == win32con.WM_DESTROY:
            for hk_id in (ID_HOTKEY_WORKHUB, ID_HOTKEY_PRIMARY_DESKTOP):
                try:
                    ctypes.windll.user32.UnregisterHotKey(hwnd, hk_id)
                except Exception:
                    pass
            self._remove_tray_icon()
            if not server.RESTARTING:
                stop_desktop_shell()
            if self.servers:
                for srv in self.servers:
                    if srv:
                        try:
                            srv.server_close()
                        except Exception:
                            pass
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def run(self, open_now: bool = False):
        self.servers = server.start_servers_in_threads()
        threading.Timer(0.15, start_desktop_shell).start()
        if open_now:
            threading.Timer(0.35, server.open_app_window).start()
        win32gui.PumpMessages()
        server.clear_pid_file()
        os._exit(0)  # 不等残留的非 daemon 线程，尽快释放 PID 让重启的新进程接管


def main():
    args = sys.argv[1:]
    open_now = '--open' in args or '--app' in args
    if '--restart' in args:
        # 等旧进程（由 server.restart_workhub 传 --pid）整个退出再接管：端口、托盘图标都随之释放，
        # 不再用 port_open 轮询（Windows 下每次探测空闲端口要耗满 0.35s 超时）
        pid_arg = next((a[6:] for a in args if a.startswith('--pid=')), '')
        if not pid_arg and server.PID_FILE.is_file():
            pid_arg = server.PID_FILE.read_text(encoding='utf-8').strip()
        old_tray = win32gui.FindWindow('WorkHubTrayWindowClass', 'WorkHubTrayHost')
        if old_tray:
            try:
                win32gui.PostMessage(old_tray, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
        if pid_arg.isdigit() and int(pid_arg) != os.getpid():
            if not _wait_pid_exit(int(pid_arg), 1.5):
                _log_tray(f'Restart: old pid {pid_arg} did not exit in 1.5s, force killing.')
                server.kill_pid_if(int(pid_arg), server.PYTHON_IMAGES)
                _wait_pid_exit(int(pid_arg), 1.0)
            WorkHubTrayApp().run(open_now=open_now)
            return
    tray_alive = bool(win32gui.FindWindow('WorkHubTrayWindowClass', 'WorkHubTrayHost'))
    if server.port_open(server.PORT):
        if tray_alive:
            if open_now:
                server.open_app_window()
            return
        _log_tray('Port 9000 active without visible tray host; stopping headless instance to take over.')
        try:
            server.stop_server()
        except SystemExit as e:
            _log_tray(f'Takeover stop_server error: {e}')
            if open_now:
                server.open_app_window()
            return
    app = WorkHubTrayApp()
    app.run(open_now=open_now)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        import traceback
        _log_tray(traceback.format_exc())
        raise
