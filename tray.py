#!/usr/bin/env python3
"""Native Windows System Tray host for WorkHub (low-memory single pythonw process).

Hosts both the WorkHub HTTP server (127.0.0.1:9000 + SAG embed bridge 24682)
and a native Windows taskbar notification area icon via pywin32 (win32gui).

usage:
  pythonw tray.py          # silent tray resident (for Windows Startup)
  pythonw tray.py --open   # start tray (if not running) and open the WorkHub App window
"""
import ctypes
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
ID_EXIT = 1099
ID_HOTKEY_WORKHUB = 1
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


def reveal_workhub_desktop(minimize_only: bool = False):
    """确保 WorkHubDesktopShell 运行并切回桌面将其显示出来。"""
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
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch('Shell.Application')
            if minimize_only:
                shell.MinimizeAll()
            else:
                shell.ToggleDesktop()
        finally:
            pythoncom.CoUninitialize()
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
                no_win = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                subprocess.run(
                    ['taskkill', '/PID', pid_txt, '/F'],
                    capture_output=True, creationflags=no_win, timeout=5,
                )
    except Exception as e:
        _log_tray(f'stop_desktop_shell error: {e!r}')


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
        try:
            ctypes.windll.user32.RegisterHotKey(
                self.hwnd,
                ID_HOTKEY_WORKHUB,
                win32con.MOD_CONTROL | win32con.MOD_ALT,
                ord('W'),
            )
        except Exception as e:
            _log_tray(f'RegisterHotKey Ctrl+Alt+W failed: {e!r}')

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
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_SHOW_DESKTOP_SHELL, '显示 / 启动 WorkHub 桌面层')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_HIDE_DESKTOP_SHELL, '关闭 WorkHub 桌面层（显露原生壁纸）')
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_OPEN_HOME, '独立窗口打开 WorkHub')
        win32gui.SetMenuDefaultItem(menu, ID_OPEN_HOME, False)
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, '')

        for idx, entry in enumerate(e for e in server.BUILTIN_ENTRIES if not e.get('external'))[:8]:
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
        if msg == win32con.WM_HOTKEY and wparam == ID_HOTKEY_WORKHUB:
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
            try:
                ctypes.windll.user32.UnregisterHotKey(hwnd, ID_HOTKEY_WORKHUB)
            except Exception:
                pass
            self._remove_tray_icon()
            threading.Thread(target=stop_desktop_shell, daemon=True).start()
            if self.servers:
                for srv in self.servers:
                    if srv:
                        threading.Thread(target=srv.shutdown, daemon=True).start()
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def run(self, open_now: bool = False):
        self.servers = server.start_servers_in_threads()
        threading.Timer(0.4, start_desktop_shell).start()
        if open_now:
            threading.Timer(0.35, server.open_app_window).start()
        win32gui.PumpMessages()


def main():
    open_now = '--open' in sys.argv[1:] or '--app' in sys.argv[1:]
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
    main()
