# -*- coding: utf-8 -*-
"""WorkHub + Seelen UI 一键切换工具（无黑框）：

usage:
  pythonw desktop_switch.py --on    # 一键开启 Seelen UI + WorkHub 桌面层 + 极简纯净桌面
  pythonw desktop_switch.py --off   # 一键退出 WorkHub + Seelen UI 并恢复原版 Windows 桌面图标
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

if sys.stdout is None:
    sys.stdout = open(os.devnull, 'w', encoding='utf-8')
if sys.stderr is None:
    sys.stderr = open(os.devnull, 'w', encoding='utf-8')

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server  # noqa: E402

WM_CLOSE = 0x0010
STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or os.name != 'nt':
        return False
    h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return False
    try:
        code = ctypes.c_uint32(0)
        if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return int(code.value) == STILL_ACTIVE
        return False
    finally:
        ctypes.windll.kernel32.CloseHandle(h)


def _pid_file_alive(path: Path) -> int:
    if not path.is_file():
        return 0
    try:
        pid = int(path.read_text(encoding='utf-8').strip())
    except Exception:
        return 0
    return pid if _pid_alive(pid) else 0


def _kill_pid(pid: int) -> None:
    if pid > 0:
        subprocess.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True, creationflags=server.NO_WINDOW)


def _spawn_pyw(script: Path) -> None:
    flags = server.NO_WINDOW | (0x00000200 if os.name == 'nt' else 0)
    subprocess.Popen(
        [server.PYTHONW_EXE, str(script)],
        cwd=str(HERE),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


def _set_desktop_hidden_safe(hidden: bool) -> None:
    try:
        server.set_desktop_icons_hidden(hidden)
    except Exception:
        pass


def turn_on() -> int:
    # 1. 拉起 Seelen UI（若已安装且未运行）
    if not server._seelen_running():
        pfn = server._get_seelen_pfn()
        if pfn:
            subprocess.Popen(['explorer.exe', f'shell:AppsFolder\\{pfn}!App'], close_fds=True)
            time.sleep(1.2)

    # 2. 隐藏原生桌面图标进入纯净模式
    _set_desktop_hidden_safe(True)

    # 3. 拉起 WorkHub 托盘与交互式桌面层
    tray_hwnd = int(ctypes.windll.user32.FindWindowW('WorkHubTrayWindowClass', 'WorkHubTrayHost') or 0)
    port_up = server.port_open(server.PORT)
    if not tray_hwnd and not port_up:
        _spawn_pyw(HERE / 'tray.py')
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if server.port_open(server.PORT):
                break
            time.sleep(0.25)
    else:
        shell_hwnd = int(ctypes.windll.user32.FindWindowW(None, 'WorkHubDesktopShell') or 0)
        shell_pid = _pid_file_alive(HERE / 'desktop_shell.pid')
        if not shell_hwnd and not shell_pid:
            _spawn_pyw(HERE / 'desktop_shell.py')

    return 0


def turn_off() -> int:
    # 1. 恢复显示原版 Windows 桌面图标
    _set_desktop_hidden_safe(False)

    # 2. 优雅关闭桌面壳与托盘宿主，并兜底清理残留进程
    u32 = ctypes.windll.user32
    for cls, title in ((None, 'WorkHubDesktopShell'), ('WorkHubTrayWindowClass', 'WorkHubTrayHost')):
        hwnd = int(u32.FindWindowW(cls, title) or 0)
        if hwnd:
            u32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    time.sleep(0.4)

    for pf in (HERE / 'desktop_shell.pid', HERE / 'workhub.pid'):
        pid = _pid_file_alive(pf)
        if pid:
            _kill_pid(pid)

    port_pid = server._pid_listening_on(server.PORT)
    if port_pid:
        _kill_pid(port_pid)

    # 3. 退出 Seelen UI
    if server._seelen_running():
        subprocess.run(['taskkill', '/IM', 'seelen-ui.exe', '/F'], capture_output=True, creationflags=server.NO_WINDOW)

    return 0


def main() -> int:
    args = sys.argv[1:]
    if '--off' in args:
        return turn_off()
    return turn_on()


if __name__ == '__main__':
    sys.exit(main())
