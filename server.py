#!/usr/bin/env python3
"""WorkHub — Personal Unified Local Workflow & App Shell (http://127.0.0.1:9000).

Unifies all local web workspaces (SAG Wiki, Proxy Control Center, TaskMirror,
Usage Monitor, Resume Showcase / Editor / Paper AI Reader, and static frontends)
into one persistent sidebar/tab/split-screen desktop shell with lazy auto-start.

usage:
  python server.py               # run in foreground
  python server.py --start       # run detached in background
  python server.py --start --app # run detached and open borderless Chrome App window
  python server.py --stop        # stop background server
"""
import concurrent.futures
import ctypes
import ctypes.wintypes
import glob
import hashlib
import http.client
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cli_profiles

if sys.stdout is None:
    sys.stdout = open(os.devnull, 'w', encoding='utf-8')
if sys.stderr is None:
    sys.stderr = open(os.devnull, 'w', encoding='utf-8')

HERE = Path(__file__).resolve().parent
PAGE = HERE / 'index.html'
FAVICON_PNG = HERE / 'favicon.png'
WORKHUB_ICO = HERE / 'workhub.ico'
CUSTOM_FILE = HERE / 'custom_entries.json'
LOCAL_CONFIG_FILE = HERE / 'local_config.json'
PREFS_FILE = HERE / 'prefs.json'
ICON_CACHE_DIR = HERE / '.icon-cache'
SEELEN_ICON_PACK = Path(os.environ.get('LOCALAPPDATA', '')) / 'com.seelen.seelen-ui' / 'gen-icon-pack'
PID_FILE = HERE / 'workhub.pid'
LOG_FILE = HERE / 'workhub.log'
APP_PROFILE_DIR = HERE / '.app-profile'
STARTUP_LNK = Path(os.environ.get('APPDATA', '')) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs' / 'Startup' / 'WorkHub.lnk'

PORT = 9000
SAG_EMBED_PORT = 24682
URL = f'http://127.0.0.1:{PORT}'
TOKEN = secrets.token_hex(16)
BOOT_ID = secrets.token_hex(6)  # 每个服务进程唯一，前端据此判断是否已切到重启后的新进程
RESTARTING = False  # 重启进行中：防重复触发，且托盘退出时保留桌面层
_RESTART_LOCK = threading.Lock()
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000) if os.name == 'nt' else 0


def _detect_python_pair() -> tuple[str, str]:
    cur = Path(sys.executable)
    if cur.stem.lower() == 'pythonw':
        py = cur.with_name('python.exe')
        return (str(py) if py.is_file() else str(cur)), str(cur)
    pyw = cur.with_name('pythonw.exe')
    return str(cur), (str(pyw) if pyw.is_file() else str(cur))


PYTHON_EXE, PYTHONW_EXE = _detect_python_pair()
NODE_EXE = shutil.which('node') or 'node'
SAG_EXE = os.path.join(
    os.environ.get('APPDATA', ''),
    'npm', 'node_modules', '@zleap-ai', 'sag', 'native', 'win32-x64', 'sag.exe',
)
TASKMIRROR_SUBMODULE = HERE / 'modules' / 'taskmirror' / 'backend' / 'app' / 'main.py'
CHROME_CANDIDATES = [
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
]


def _expand_placeholders(val, extra: dict | None = None):
    if isinstance(val, str):
        mapping = {
            '{PYTHON}': PYTHON_EXE,
            '{PYTHONW}': PYTHONW_EXE,
            '{NODE}': NODE_EXE,
            '{HERE}': str(HERE),
            '{APPDATA}': os.environ.get('APPDATA', ''),
            '{LOCALAPPDATA}': os.environ.get('LOCALAPPDATA', ''),
            '{USERPROFILE}': os.environ.get('USERPROFILE', ''),
        }
        if extra:
            mapping.update(extra)
        out = val
        for k, v in mapping.items():
            out = out.replace(k, str(v))
        return out
    if isinstance(val, list):
        return [_expand_placeholders(x, extra) for x in val]
    if isinstance(val, dict):
        return {k: _expand_placeholders(v, extra) for k, v in val.items()}
    return val


def load_local_config() -> dict:
    if not LOCAL_CONFIG_FILE.is_file():
        return {}
    try:
        data = json.loads(LOCAL_CONFIG_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f'local_config.json 解析失败，已回落默认配置：{e!r}', file=sys.stderr, flush=True)
        return {}


LOCAL_CFG = load_local_config()


def _cfg_list(key: str, default: list) -> list:
    v = LOCAL_CFG.get(key)
    return v if isinstance(v, list) and v else default

# Static directory mounts loaded from optional local_config.json
STATIC_MOUNTS = {
    k: Path(_expand_placeholders(v))
    for k, v in (LOCAL_CFG.get('static_mounts') or {}).items()
    if isinstance(v, str) and v.strip()
}

# Managed local services (builtin TaskMirror submodule + optional local_config.json overrides)
SERVICES = {
    'taskmirror': {
        'id': 'taskmirror',
        'name': 'TaskMirror 任务看板',
        'port': 8801,
        'desc': '内置子模块 · AI 原生 SQLite 任务看板',
        'check_path': str(TASKMIRROR_SUBMODULE),
        'cmd': [PYTHON_EXE, '-m', 'app.main'],
        'cwd': str(TASKMIRROR_SUBMODULE.parent.parent),
        'env': {'PYTHONUTF8': '1', 'TASKBOARD_PORT': '{PORT}', 'TASKBOARD_HOST': '127.0.0.1'},
        'log_path': str(HERE / 'logs_taskmirror.log'),
    },
}
for _sid, _spec in (LOCAL_CFG.get('services') or {}).items():
    if isinstance(_spec, dict) and str(_spec.get('port', '')).isdigit():
        _merged = dict(_spec)
        _merged['port'] = int(_merged['port'])
        _merged.setdefault('id', _sid)
        _merged.setdefault('name', _sid)
        _merged.setdefault('desc', '')
        _merged['check_path'] = _expand_placeholders(str(_merged.get('check_path') or ''))
        SERVICES[_sid] = _merged

SPACES = [
    {
        'id': 'home', 'name': 'Home', 'rail_label': 'Home', 'tone': 'indigo',
        'subtitle': '全局总览与首页常驻快启',
        'desc': '自定义首页醒目快启、四大空间态势与服务状态总控',
    },
    {
        'id': 'infra', 'name': 'Infra', 'rail_label': 'Infra', 'tone': 'indigo',
        'subtitle': '研发与 AI 基建',
        'desc': '任务看板、本地服务与开发 IDE 工具链',
    },
    {
        'id': 'studio', 'name': 'Studio', 'rail_label': 'Studio', 'tone': 'emerald',
        'subtitle': '作品集 · 论文前沿 · 技术项目库',
        'desc': '个人作品集、论文阅读与技术项目持续扩展区',
    },
    {
        'id': 'arcade', 'name': 'Arcade', 'rail_label': 'Arcade', 'tone': 'amber',
        'subtitle': 'Steam / Epic 游戏 · 娱乐与影音',
        'desc': '本地 Steam / Epic 游戏自动收录、娱乐项目与休闲影音',
    },
    {
        'id': 'system', 'name': 'System', 'rail_label': 'Sys', 'tone': 'slate',
        'subtitle': '本机软件与桌面文件箱',
        'desc': '桌面全部软件实时索引、分类文件箱与硬件外设',
    },
]

_DEFAULT_ENTRIES = [
    {
        'id': 'taskmirror', 'space': 'infra', 'sub_group': 'AI & Dev Services',
        'group': '研发基建', 'name': 'TaskMirror 看板',
        'subtitle': 'AI Agent 任务管理与看板 (8801)', 'url': 'http://127.0.0.1:8801/',
        'service': 'taskmirror', 'icon': 'kanban', 'keywords': 'taskmirror 看板 任务 8801 infra',
    },
    {
        'id': 'ent-bilibili', 'space': 'arcade', 'sub_group': 'Media & Chill',
        'group': '娱乐与放松', 'name': 'B站 · 哔哩哔哩',
        'subtitle': '独立标签直接打开 · 追番视频', 'url': 'https://www.bilibili.com/',
        'service': None, 'icon': 'bilibili', 'external': True, 'keywords': 'bilibili b站 视频 娱乐 番剧 arcade',
    },
    {
        'id': 'ent-music', 'space': 'arcade', 'sub_group': 'Media & Chill',
        'group': '娱乐与放松', 'name': '网易云音乐',
        'subtitle': '独立标签直接打开 · 背景音乐', 'url': 'https://music.163.com/',
        'service': None, 'icon': 'netease', 'external': True, 'keywords': 'music 音乐 网易云 听歌 娱乐 arcade',
    },
]

BUILTIN_ENTRIES = _cfg_list('entries', _DEFAULT_ENTRIES)

_DEFAULT_SCENES = [
    {
        'id': 'all',
        'name': '全部视图',
        'icon': '🌐',
        'desc': '展示所有工作、技术与娱乐入口',
        'start_services': [],
        'sleep_services': [],
        'entry_ids': [],
        'open': [],
        'split': False,
    },
    {
        'id': 'work',
        'name': '研发工作',
        'icon': '💼',
        'desc': '专注研发与任务推进',
        'start_services': ['taskmirror'],
        'sleep_services': [],
        'entry_ids': ['taskmirror'],
        'open': ['taskmirror'],
        'split': False,
    },
    {
        'id': 'study',
        'name': '研究与学习',
        'icon': '📚',
        'desc': '专注作品集、论文阅读与技术项目',
        'start_services': [],
        'sleep_services': [],
        'entry_ids': [],
        'open': [],
        'split': False,
    },
    {
        'id': 'play',
        'name': '娱乐放松',
        'icon': '🎮',
        'desc': '下班模式：休眠后台研发服务释放内存，切入 Steam 游戏大厅',
        'start_services': [],
        'sleep_services': list(SERVICES.keys()),
        'entry_ids': ['ent-bilibili', 'ent-music'],
        'open': [],
        'split': False,
    },
]

SCENES = _cfg_list('scenes', _DEFAULT_SCENES)

_DEFAULT_WORKFLOWS = [
    {
        'id': 'dev',
        'name': '研发看板模式',
        'desc': '一键拉起内置子模块 TaskMirror 任务看板 (8801)',
        'services': ['taskmirror'],
        'open': ['taskmirror'],
        'split': False,
    },
]

WORKFLOWS = _cfg_list('workflows', _DEFAULT_WORKFLOWS)

# 按服务分锁：一个服务等端口（最长 12s）不再卡住其他服务的启停
_SVC_LOCKS: dict[str, threading.Lock] = {}
_SVC_LOCKS_GUARD = threading.Lock()


def _svc_lock(svc_id: str) -> threading.Lock:
    with _SVC_LOCKS_GUARD:
        return _SVC_LOCKS.setdefault(svc_id, threading.Lock())


def port_open(port: int) -> bool:
    try:
        socket.create_connection(('127.0.0.1', port), timeout=0.35).close()
        return True
    except OSError:
        return False


def _spawn_detached(cmd, cwd=None, env=None, log_path=None):
    out_stream = open(log_path, 'ab') if log_path else subprocess.DEVNULL
    kw = dict(cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out_stream, stderr=subprocess.STDOUT, close_fds=True)
    # 注意：Windows 下 CREATE_NO_WINDOW 与 DETACHED_PROCESS 互斥，只用 CREATE_NO_WINDOW + NEW_PROCESS_GROUP
    base_flags = NO_WINDOW | (0x00000200 if os.name == 'nt' else 0)
    try:
        return subprocess.Popen(cmd, creationflags=base_flags | (0x01000000 if os.name == 'nt' else 0), **kw)
    except (PermissionError, OSError):
        return subprocess.Popen(cmd, creationflags=base_flags, **kw)


def _pid_listening_on(port: int):
    try:
        out = subprocess.check_output(
            ['netstat', '-ano', '-p', 'TCP'],
            text=True, errors='replace', timeout=5, creationflags=NO_WINDOW,
        )
        pat = re.compile(r'^\s*TCP\s+(?:127\.0\.0\.1|0\.0\.0\.0|\[::1\]|\[::\]):%d\s+\S+\s+LISTENING\s+(\d+)\s*$' % port, re.M)
        m = pat.search(out)
        return int(m.group(1)) if m else None
    except Exception:
        return None


PYTHON_IMAGES = ('python.exe', 'pythonw.exe')


def _pid_image(pid: int) -> str:
    """PID 对应的 exe 文件名（小写）；进程不存在或无权查询返回空串。"""
    if os.name != 'nt' or not pid:
        return ''
    k32 = ctypes.WinDLL('kernel32')
    k32.OpenProcess.restype = ctypes.wintypes.HANDLE
    k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ''
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.wintypes.DWORD(len(buf))
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return ''
        return os.path.basename(buf.value).lower()
    finally:
        k32.CloseHandle(h)


def kill_pid_if(pid, images) -> bool:
    """仅当 PID 的映像名在 images 内才强杀：防 PID 文件过期 / 端口被别的程序占用时误杀无关进程。"""
    if not pid or _pid_image(int(pid)) not in images:
        return False
    subprocess.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True, timeout=10, creationflags=NO_WINDOW)
    return True


def _write_pid_file():
    PID_FILE.write_text(str(os.getpid()), encoding='utf-8')


def clear_pid_file():
    try:
        if PID_FILE.read_text(encoding='utf-8').strip() == str(os.getpid()):
            PID_FILE.unlink()
    except OSError:
        pass


def _wait_port(port: int, want_up: bool, timeout_sec: float = 12.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if port_open(port) == want_up:
            return True
        time.sleep(0.25)
    return port_open(port) == want_up


def start_service(svc_id: str) -> dict:
    if svc_id not in SERVICES:
        raise ValueError(f'未知服务：{svc_id}')
    spec = SERVICES[svc_id]
    # Start dependencies first (e.g. sag_glm before sag_web)
    for dep in spec.get('depends') or []:
        if dep not in SERVICES:
            raise ValueError(f'{svc_id} 依赖的服务 {dep} 未定义')
        with _svc_lock(dep):
            if not port_open(SERVICES[dep]['port']):
                _start_single_unlocked(dep)
    with _svc_lock(svc_id):
        if port_open(spec['port']):
            return {'id': svc_id, 'up': True, 'msg': f"{spec['name']} 已在运行"}
        ok = _start_single_unlocked(svc_id)
        return {'id': svc_id, 'up': ok, 'msg': f"{spec['name']} {'已启动' if ok else '启动超时，请检查日志'}"}


def _start_single_unlocked(svc_id: str) -> bool:
    spec = SERVICES[svc_id]
    port = int(spec['port'])
    if port_open(port):
        return True
    check_path = spec.get('check_path') or ''
    if check_path and not os.path.exists(check_path):
        raise ValueError(f'未找到服务入口文件：{check_path}')

    if spec.get('kind') == 'sag_web' or (svc_id == 'sag_web' and os.path.exists(SAG_EXE)):
        if not os.path.exists(SAG_EXE):
            raise ValueError(f'未找到 SAG 可执行文件：{SAG_EXE}')
        r = subprocess.run([SAG_EXE, 'service', 'status'], capture_output=True, timeout=8, creationflags=NO_WINDOW)
        if r.returncode != 0:
            _spawn_detached([SAG_EXE, 'service', 'serve'], cwd=os.path.dirname(SAG_EXE))
            time.sleep(1.5)
        r = subprocess.run([SAG_EXE, 'api', 'web', 'start', '--host', '127.0.0.1'], capture_output=True, timeout=20, creationflags=NO_WINDOW)
        if r.returncode != 0:
            print(f'sag api web start rc={r.returncode}: {r.stderr[-500:]!r}', file=sys.stderr, flush=True)
        return _wait_port(port, True, 10.0)

    extra = {'{PORT}': str(port)}
    pre_port = spec.get('pre_port_check')
    pre_cmd = spec.get('pre_cmd')
    if pre_cmd and (not pre_port or not port_open(int(pre_port))):
        r = subprocess.run(_expand_placeholders(pre_cmd, extra), capture_output=True, timeout=30, creationflags=NO_WINDOW)
        if r.returncode != 0:
            print(f'{svc_id} pre_cmd rc={r.returncode}: {r.stderr[-500:]!r}', file=sys.stderr, flush=True)

    cmd = _expand_placeholders(spec.get('cmd') or [PYTHON_EXE, check_path], extra)
    cwd = _expand_placeholders(spec.get('cwd') or (os.path.dirname(check_path) if check_path else str(HERE)), extra)
    env = dict(os.environ)
    for k, v in _expand_placeholders(spec.get('env') or {}, extra).items():
        env[str(k)] = str(v)
    log_path = _expand_placeholders(spec.get('log_path'), extra) if spec.get('log_path') else None
    _spawn_detached(cmd, cwd=cwd, env=env, log_path=log_path)
    return _wait_port(port, True, 12.0)


def stop_service(svc_id: str) -> dict:
    if svc_id not in SERVICES:
        raise ValueError(f'未知服务：{svc_id}')
    spec = SERVICES[svc_id]
    port = int(spec['port'])
    with _svc_lock(svc_id):
        stop_cmd = spec.get('stop_cmd')
        if stop_cmd:
            subprocess.run(_expand_placeholders(stop_cmd, {'{PORT}': str(port)}), capture_output=True, timeout=15, creationflags=NO_WINDOW)
        elif (spec.get('kind') == 'sag_web' or svc_id == 'sag_web') and os.path.exists(SAG_EXE):
            subprocess.run([SAG_EXE, 'api', 'web', 'stop'], capture_output=True, timeout=15, creationflags=NO_WINDOW)
        else:
            pid = _pid_listening_on(port)
            exe = os.path.basename(str(_expand_placeholders((spec.get('cmd') or [PYTHON_EXE])[0]))).lower()
            images = PYTHON_IMAGES if exe in PYTHON_IMAGES else (exe, exe + '.exe')
            if pid and not kill_pid_if(pid, images):
                return {'id': svc_id, 'up': True, 'msg': f"端口 {port} 被其他程序（{_pid_image(pid) or pid}）占用，未强杀"}
        closed = _wait_port(port, False, 8.0)
        return {'id': svc_id, 'up': not closed, 'msg': f"{spec['name']} {'已停止' if closed else '停止失败'}"}


_PORT_POOL = concurrent.futures.ThreadPoolExecutor(8, thread_name_prefix='port-probe')  # 前端每 6s 轮询，复用线程


def all_services_status():
    items = list(SERVICES.values())
    ups = list(_PORT_POOL.map(lambda s: port_open(s['port']), items))
    out = []
    for s, up in zip(items, ups):
        out.append({
            'id': s['id'],
            'name': s['name'],
            'port': s['port'],
            'desc': s['desc'],
            'up': up,
            'available': os.path.exists(s['check_path']),
        })
    return out


def load_custom_entries():
    if not CUSTOM_FILE.is_file():
        return []
    try:
        data = json.loads(CUSTOM_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, list) else []
    except Exception:
        return []


# 多线程 HTTP 下 prefs / 自定义入口都是 读-改-写，串行化防丢更新
_FILE_LOCK = threading.RLock()


def save_custom_entries(entries):
    cli_profiles._atomic_write_text(CUSTOM_FILE, json.dumps(entries, ensure_ascii=False, indent=2))


_DEFAULT_PINNED_QUICK = [
    {'type': 'app', 'id': 'steam'},
    {'type': 'app', 'id': 'wechat'},
    {'type': 'entry', 'id': 'taskmirror'},
]
DEFAULT_PINNED_QUICK = _cfg_list('default_pinned_quick', _DEFAULT_PINNED_QUICK)


def _normalize_pinned_quick(raw) -> list[dict]:
    if not isinstance(raw, list):
        return [dict(x) for x in DEFAULT_PINNED_QUICK]
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        t = str(item.get('type') or '').strip()
        i = str(item.get('id') or '').strip()
        if t not in ('entry', 'app', 'steam') or not i:
            continue
        key = (t, i)
        if key in seen:
            continue
        seen.add(key)
        out.append({'type': t, 'id': i})
        if len(out) >= 16:
            break
    return out


def _scene_ids() -> set:
    return {'all'} | {s.get('id') for s in SCENES if isinstance(s, dict)}


def load_prefs():
    default = {
        'theme': 'light',
        'sidebar_collapsed': False,
        'active_scene': 'all',
        'ui_zoom': 1.0,
        'pinned_quick': [dict(x) for x in DEFAULT_PINNED_QUICK],
    }
    if not PREFS_FILE.is_file():
        return default
    try:
        d = json.loads(PREFS_FILE.read_text(encoding='utf-8'))
    except Exception:
        return default
    if not isinstance(d, dict):
        return default
    scene = d.get('active_scene')
    if scene not in _scene_ids():
        scene = 'all'
    try:
        zoom = float(d.get('ui_zoom', 1.0))
    except (TypeError, ValueError):
        zoom = 1.0
    zoom = max(0.85, min(1.5, round(zoom, 2)))
    pinned = _normalize_pinned_quick(d['pinned_quick']) if 'pinned_quick' in d else [dict(x) for x in DEFAULT_PINNED_QUICK]
    return {
        'theme': d.get('theme') if d.get('theme') in ('light', 'dark') else 'light',
        'sidebar_collapsed': bool(d.get('sidebar_collapsed', False)),
        'active_scene': scene,
        'ui_zoom': zoom,
        'pinned_quick': pinned,
    }


def save_prefs(patch):
    with _FILE_LOCK:
        return _save_prefs_unlocked(patch)


def _save_prefs_unlocked(patch):
    cur = load_prefs()
    if patch.get('theme') in ('light', 'dark'):
        cur['theme'] = patch['theme']
    if 'sidebar_collapsed' in patch:
        cur['sidebar_collapsed'] = bool(patch['sidebar_collapsed'])
    if patch.get('active_scene') in _scene_ids():
        cur['active_scene'] = patch['active_scene']
    if 'ui_zoom' in patch:
        try:
            z = float(patch['ui_zoom'])
            cur['ui_zoom'] = max(0.85, min(1.5, round(z, 2)))
        except (TypeError, ValueError):
            pass
    if 'pinned_quick' in patch:
        cur['pinned_quick'] = _normalize_pinned_quick(patch['pinned_quick'])
    cli_profiles._atomic_write_text(PREFS_FILE, json.dumps(cur, ensure_ascii=False, indent=2))
    return cur


def get_autostart_enabled() -> bool:
    return bool(STARTUP_LNK.parent.exists() and STARTUP_LNK.is_file())


def set_autostart_enabled(enabled: bool) -> bool:
    STARTUP_LNK.parent.mkdir(parents=True, exist_ok=True)
    if not enabled:
        if STARTUP_LNK.exists():
            STARTUP_LNK.unlink()
        return False

    tray_script = str(HERE / 'tray.py')
    ico_path = str(WORKHUB_ICO) if WORKHUB_ICO.is_file() else ''
    try:
        import win32com.client  # type: ignore
        ws = win32com.client.Dispatch('WScript.Shell')
        sc = ws.CreateShortcut(str(STARTUP_LNK))
        sc.TargetPath = PYTHONW_EXE
        sc.Arguments = f'"{tray_script}"'
        sc.WorkingDirectory = str(HERE)
        if ico_path:
            sc.IconLocation = ico_path
        sc.Description = 'WorkHub 个人工作台后台托盘'
        sc.Save()
    except Exception:
        # 路径走环境变量传入、不拼进脚本：路径里有 " $ ` 也不会被 PowerShell 解释执行
        ps = (
            '$ws = New-Object -ComObject WScript.Shell; '
            '$sc = $ws.CreateShortcut($env:WH_LNK); '
            '$sc.TargetPath = $env:WH_EXE; '
            '$sc.Arguments = \'"\' + $env:WH_TRAY + \'"\'; '
            '$sc.WorkingDirectory = $env:WH_HERE; '
            'if ($env:WH_ICO) { $sc.IconLocation = $env:WH_ICO }; '
            '$sc.Description = "WorkHub 个人工作台后台托盘"; $sc.Save()'
        )
        env = dict(os.environ, WH_LNK=str(STARTUP_LNK), WH_EXE=PYTHONW_EXE, WH_TRAY=tray_script,
                   WH_HERE=str(HERE), WH_ICO=ico_path)
        subprocess.run(
            ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', ps],
            check=True, capture_output=True, creationflags=NO_WINDOW, env=env, timeout=30,
        )
    return get_autostart_enabled()


_SEELEN_PFN_CACHE: str | None = None
_SEELEN_MISS_AT = 0.0


def _get_seelen_pfn() -> str:
    global _SEELEN_PFN_CACHE, _SEELEN_MISS_AT
    if _SEELEN_PFN_CACHE or (_SEELEN_PFN_CACHE == '' and time.time() - _SEELEN_MISS_AT < 300):
        return _SEELEN_PFN_CACHE
    pkg_dir = Path(os.environ.get('LOCALAPPDATA', '')) / 'Packages'
    if pkg_dir.is_dir():
        for p in pkg_dir.glob('Seelen.SeelenUI_*'):
            _SEELEN_PFN_CACHE = p.name
            return _SEELEN_PFN_CACHE
    for p in glob.glob(r'C:\Program Files\WindowsApps\Seelen.SeelenUI_*'):
        name = Path(p).name
        parts = name.split('_')
        if len(parts) >= 2:
            _SEELEN_PFN_CACHE = f'{parts[0]}_{parts[-1]}'
            return _SEELEN_PFN_CACHE
    try:
        r = subprocess.run(
            ['powershell', '-NoProfile', '-Command',
             "(Get-AppxPackage -Name 'Seelen.SeelenUI' | Select-Object -First 1 -ExpandProperty PackageFamilyName)"],
            capture_output=True, text=True, timeout=6, creationflags=NO_WINDOW,
        )
        pfn = (r.stdout or '').strip()
        if pfn:
            _SEELEN_PFN_CACHE = pfn
            return pfn
    except Exception:
        pass
    _SEELEN_PFN_CACHE, _SEELEN_MISS_AT = '', time.time()
    return ''


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ('dwSize', ctypes.c_uint32),
        ('cntUsage', ctypes.c_uint32),
        ('th32ProcessID', ctypes.c_uint32),
        ('th32DefaultHeapID', ctypes.c_size_t),
        ('th32ModuleID', ctypes.c_uint32),
        ('cntThreads', ctypes.c_uint32),
        ('th32ParentProcessID', ctypes.c_uint32),
        ('pcPriClassBase', ctypes.c_int32),
        ('dwFlags', ctypes.c_uint32),
        ('szExeFile', ctypes.c_wchar * 260),
    ]


def _pids_by_exe(exe_name: str) -> set[int]:
    """用原生 Win32 快照 API 零弹窗、零子进程查找指定 exe 的所有 PID。"""
    if os.name != 'nt' or not exe_name:
        return set()
    target = exe_name.lower()
    pids: set[int] = set()
    k32 = ctypes.WinDLL('kernel32')  # 独立实例声明 64 位 HANDLE 签名，不影响全局 windll
    k32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [ctypes.wintypes.HANDLE, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap in (None, 0, -1, ctypes.c_void_p(-1).value):
        return pids
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not k32.Process32FirstW(snap, ctypes.byref(pe)):
            return pids
        while True:
            if (pe.szExeFile or '').lower() == target:
                pids.add(int(pe.th32ProcessID))
            if not k32.Process32NextW(snap, ctypes.byref(pe)):
                break
        return pids
    except Exception:
        return pids
    finally:
        k32.CloseHandle(snap)


def _seelen_running() -> bool:
    """用原生 Win32 快照 API 零弹窗、零子进程检测 seelen-ui.exe。"""
    return bool(_pids_by_exe('seelen-ui.exe'))


_IGNORED_WAKE_CLASSES = frozenset({
    'LauncherSystemTrayHandler',
    'Chrome_SystemMessageWindow',
    'Base_PowerMessageWindow',
    'MSCTFIME UI',
    'IME',
    'Default IME',
})


def _wake_running_app_window(exe_name: str) -> bool:
    """将已在后台或托盘运行的 GUI 应用主窗口重新显示并拉到前台。"""
    if os.name != 'nt':
        return False
    pids = _pids_by_exe(exe_name)
    if not pids:
        return False
    wt = ctypes.wintypes
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    candidates: list[tuple[int, int, int]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lp):
        pid = wt.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) not in pids:
            return True
        if u32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        cls_buf = ctypes.create_unicode_buffer(128)
        u32.GetClassNameW(hwnd, cls_buf, 128)
        cls_name = cls_buf.value or ''
        if cls_name in _IGNORED_WAKE_CLASSES or cls_name.startswith(('SoPY_', 'Sogou_')):
            return True
        iconic = bool(u32.IsIconic(hwnd))
        rc = wt.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(rc))
        w = rc.right - rc.left
        h_px = rc.bottom - rc.top
        if iconic or (w >= 300 and h_px >= 200 and rc.left > -4000 and rc.top > -4000):
            candidates.append((0 if iconic else 1, max(0, w) * max(0, h_px), int(hwnd)))
        return True

    u32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not candidates:
        return False
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    target_hwnd = candidates[0][2]

    u32.AllowSetForegroundWindow(0xFFFFFFFF)
    if not u32.IsWindowVisible(target_hwnd):
        u32.ShowWindow(target_hwnd, 5)  # SW_SHOW
    if u32.IsIconic(target_hwnd):
        u32.ShowWindow(target_hwnd, 9)  # SW_RESTORE

    fg_hwnd = u32.GetForegroundWindow()
    cur_tid = k32.GetCurrentThreadId()
    fg_tid = u32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    target_tid = u32.GetWindowThreadProcessId(target_hwnd, None)
    attached_fg = bool(fg_tid and fg_tid != cur_tid and u32.AttachThreadInput(cur_tid, fg_tid, True))
    attached_target = bool(target_tid and target_tid != cur_tid and target_tid != fg_tid and u32.AttachThreadInput(cur_tid, target_tid, True))
    try:
        u32.BringWindowToTop(target_hwnd)
        u32.SetForegroundWindow(target_hwnd)
    finally:
        if attached_target:
            u32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            u32.AttachThreadInput(cur_tid, fg_tid, False)
    return True


_BUILTIN_LOCAL_APPS = [
    {
        'id': 'seelen_ui',
        'name': 'Seelen UI 桌面壳',
        'icon': 'sparkles',
        'scene': 'all',
        'desc': '类 macOS 顶部状态栏 + 底部悬浮 Dock',
        'kind': 'msix',
    },
    {
        'id': 'steam',
        'name': 'Steam 游戏库',
        'icon': 'gamepad',
        'scene': 'play',
        'desc': 'PC 游戏库与大屏娱乐启动',
        'kind': 'exe',
        'paths': [
            r'D:\games\steam\steam.exe',
            r'D:\Steam\steam.exe',
            r'C:\Program Files (x86)\Steam\steam.exe',
            r'C:\Program Files\Steam\steam.exe',
        ],
    },
    {
        'id': 'epic',
        'name': 'Epic Games 平台',
        'icon': 'epic',
        'scene': 'play',
        'desc': 'Epic 游戏商店与本地游戏库',
        'kind': 'exe',
        'paths': [
            r'D:\Program Files (x86)\Epic Games\Launcher\Portal\Binaries\Win64\EpicGamesLauncher.exe',
            r'D:\Program Files (x86)\Epic Games\Launcher\Portal\Binaries\Win32\EpicGamesLauncher.exe',
            r'C:\Program Files (x86)\Epic Games\Launcher\Portal\Binaries\Win64\EpicGamesLauncher.exe',
            r'C:\Program Files (x86)\Epic Games\Launcher\Portal\Binaries\Win32\EpicGamesLauncher.exe',
        ],
    },
    {
        'id': 'wechat',
        'name': '微信 PC 版',
        'icon': 'link',
        'scene': 'all',
        'desc': '个人微信快捷拉起',
        'kind': 'exe',
        'paths': [
            r'D:\Program Files (x86)\Tencent\Weixin\Weixin.exe',
            r'C:\Program Files\Tencent\Weixin\Weixin.exe',
            r'C:\Program Files (x86)\Tencent\WeChat\WeChat.exe',
            r'D:\Program Files\Tencent\WeChat\WeChat.exe',
        ],
    },
    {
        'id': 'cloudmusic',
        'name': '网易云音乐',
        'icon': 'headphones',
        'scene': 'play',
        'desc': '桌面音乐播放器',
        'kind': 'exe',
        'paths': [
            r'C:\Program Files\Netease\CloudMusic\cloudmusic.exe',
            r'D:\Program Files (x86)\Netease\CloudMusic\cloudmusic.exe',
            r'C:\Program Files (x86)\Netease\CloudMusic\cloudmusic.exe',
        ],
    },
]
_EXTRA_LOCAL_APPS = [
    dict(a, paths=_expand_placeholders(a.get('paths') or []))
    for a in (LOCAL_CFG.get('extra_local_apps') or [])
    if isinstance(a, dict) and a.get('id')
]
LOCAL_APP_SPECS = _BUILTIN_LOCAL_APPS + _EXTRA_LOCAL_APPS


def _resolve_local_app(spec: dict):
    if spec.get('kind') == 'msix' and spec['id'] == 'seelen_ui':
        pfn = _get_seelen_pfn()
        return pfn if pfn else None
    if spec.get('aumid'):  # 商店（MSIX）应用：没有普通快捷方式，按包目录判断是否已安装
        pfn = spec['aumid'].split('!')[0]
        return spec['aumid'] if (Path(os.environ.get('LOCALAPPDATA', '')) / 'Packages' / pfn).is_dir() else None
    for p in spec.get('paths') or []:
        if os.path.exists(p):
            return p
    return None


def detect_local_apps() -> list[dict]:
    seelen_up = _seelen_running()
    out = []
    for spec in LOCAL_APP_SPECS:
        resolved = _resolve_local_app(spec)
        out.append({
            'id': spec['id'],
            'name': spec['name'],
            'icon': spec['icon'],
            'scene': spec['scene'],
            'desc': spec['desc'],
            'installed': bool(resolved),
            'running': seelen_up if spec['id'] == 'seelen_ui' else False,
        })
    return out


def launch_local_app(app_id: str) -> str:
    if app_id == 'taskmgr':  # 首页「本机性能」卡片；系统程序，不进本机软件列表
        if not _wake_running_app_window('Taskmgr.exe'):
            os.startfile('taskmgr.exe')  # ShellExecute 处理其自动提权
        return '已打开任务管理器'
    spec = next((s for s in LOCAL_APP_SPECS if s['id'] == app_id), None)
    if not spec:
        raise ValueError(f'未知本机应用：{app_id}')
    resolved = _resolve_local_app(spec)
    if not resolved:
        raise ValueError(f'{spec["name"]} 未安装或未在默认路径找到')
    if spec.get('kind') == 'msix' and app_id == 'seelen_ui':
        subprocess.Popen(['explorer.exe', f'shell:AppsFolder\\{resolved}!App'], close_fds=True)
        return f'已拉起 {spec["name"]}'
    if spec.get('aumid'):
        if spec.get('exe') and _wake_running_app_window(spec['exe']):
            return f'已唤起 {spec["name"]}'
        subprocess.Popen(['explorer.exe', 'shell:AppsFolder\\' + resolved], close_fds=True)
        return f'已启动 {spec["name"]}'
    if spec.get('kind') == 'bat':
        _spawn_detached(['cmd.exe', '/c', resolved], cwd=os.path.dirname(resolved))
        return f'已启动 {spec["name"]}'
    exe_name = os.path.basename(resolved)
    if _wake_running_app_window(exe_name):
        return f'已唤起 {spec["name"]}'
    if app_id == 'epic' and _pids_by_exe(exe_name):
        os.startfile('com.epicgames.launcher://store')
        return f'已唤起 {spec["name"]}'
    if os.name == 'nt':
        os.startfile(resolved)
    else:
        subprocess.Popen([resolved], cwd=os.path.dirname(resolved), close_fds=True)
    return f'已启动 {spec["name"]}'


def switch_scene(scene_id: str, auto_manage: bool = False) -> dict:
    sc = next((s for s in SCENES if s['id'] == scene_id), None)
    if not sc:
        raise ValueError(f'未知场景：{scene_id}')
    save_prefs({'active_scene': scene_id})
    stopped = []
    started = []
    if auto_manage:
        for sid in sc.get('sleep_services') or []:
            if sid in SERVICES and port_open(SERVICES[sid]['port']):
                try:
                    stopped.append(stop_service(sid))
                except Exception as e:
                    stopped.append({'id': sid, 'up': True, 'msg': str(e)})
        for sid in sc.get('start_services') or []:
            if sid in SERVICES and not port_open(SERVICES[sid]['port']):
                try:
                    started.append(start_service(sid))
                except Exception as e:
                    started.append({'id': sid, 'up': False, 'msg': str(e)})
    return {
        'scene': sc,
        'started': started,
        'stopped': stopped,
        'workspace': workspace_payload(),
    }


def get_desktop_icons_hidden() -> bool:
    if os.name != 'nt':
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced') as k:
            val, _ = winreg.QueryValueEx(k, 'HideIcons')
            return bool(int(val) == 1)
    except Exception:
        return False


def _find_desktop_defview() -> int:
    if os.name != 'nt':
        return 0
    u32 = ctypes.windll.user32
    progman = u32.FindWindowW('Progman', None)
    if progman:
        defview = u32.FindWindowExW(progman, 0, 'SHELLDLL_DefView', None)
        if defview:
            return int(defview)
    found = [0]
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lp):
        dv = u32.FindWindowExW(hwnd, 0, 'SHELLDLL_DefView', None)
        if dv:
            found[0] = int(dv)
            return False
        return True

    u32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found[0]


_ICONS_LOCK = threading.Lock()


def set_desktop_icons_hidden(hidden: bool) -> bool:
    with _ICONS_LOCK:  # 0x7402 是「切换」不是「设为」，并发两次会互相抵消
        return _set_desktop_icons_hidden_unlocked(bool(hidden))


def _set_desktop_icons_hidden_unlocked(want: bool) -> bool:
    if get_desktop_icons_hidden() == want:
        return want
    hwnd = _find_desktop_defview()
    if not hwnd:
        raise RuntimeError('未找到 Windows 桌面视图窗口 (SHELLDLL_DefView)')
    ctypes.windll.user32.SendMessageW(ctypes.c_void_p(hwnd), 0x0111, 0x7402, 0)
    time.sleep(0.15)
    return get_desktop_icons_hidden()


USER_DESKTOP = Path.home() / 'Desktop'
PUBLIC_DESKTOP = Path(os.environ.get('PUBLIC', r'C:\Users\Public')) / 'Desktop'
USER_START_MENU = Path(os.environ.get('APPDATA', '')) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'
PUBLIC_START_MENU = Path(os.environ.get('PROGRAMDATA', r'C:\ProgramData')) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'

_START_MENU_SKIP_DIRS = frozenset({
    'startup', '启动', 'accessibility', 'administrative tools',
    'windows administrative tools', 'maintenance', 'system tools', 'windows system',
})
_START_MENU_SKIP_RE = re.compile(
    r'(?:^|\b|_|-)(?:uninstall|uninst|remove|readme|read me|help|manual|documentation|docs|'
    r'website|web site|homepage|license|licence|changelog|release notes|faq|example scripts|'
    r'edit .* config|updater|repair|modify|command prompt|developer powershell|'
    r'developer command|x64 native|x86 native|cross tools)(?:\b|_|-|$)|'
    r'卸载|帮助|说明|文档|自述|官网|主页|更新日志|使用手册|许可',
    re.I,
)


def _classify_desktop_app(name: str, folder_name: str) -> str:
    if folder_name.startswith('01_'):
        return '工作与开发'
    if folder_name.startswith('02_'):
        return '游戏与娱乐'
    if folder_name.startswith('04_'):
        return '硬件与工具'
    low = name.lower()
    if any(k in low for k in ('steam', 'epic', 'taptap', 'wegame', '5e', '完美', '战网', '影之刃', '加速器', 'potplayer')):
        return '游戏与娱乐'
    if any(k in low for k in ('微信', 'qq', 'yy', '企业微信', '腾讯会议', '腾讯视频', '音乐', '淘宝', '有道')):
        return '沟通与影音'
    if any(k in low for k in (
        'cherry', 'icue', 'logitech', 'cpu-z', 'afterburner', 'g-menu', 'display widget',
        'ultraiso', 'win32disk', 'snipaste', '迅雷', 'powertoys', 'everything', '7-zip',
        'bandizip', 'clash', 'nvidia', 'obs', 'utools',
    )):
        return '硬件与工具'
    return '工作与开发'


def _is_broken_url_shortcut(fp: Path) -> bool:
    try:
        raw = fp.read_bytes()
    except OSError:
        return False
    text = None
    for enc in ('utf-8-sig', 'utf-8', 'gbk', 'mbcs'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return False
    for line in text.splitlines():
        s = line.strip()
        if s.lower().startswith('iconfile='):
            target = os.path.expandvars(s.split('=', 1)[1].strip().strip('"'))
            if len(target) >= 3 and target[1:3] in (':\\', ':/') and target.lower().endswith('.exe') and not os.path.exists(target):
                return True
    return False


def _safe_iterdir(p: Path) -> list[Path]:
    """无权限/被占用的目录跳过，别让一个子目录拖垮整个桌面扫描。"""
    try:
        return list(p.iterdir())
    except OSError:
        return []


def scan_desktop_items() -> dict:
    folders: list[dict] = []
    files: list[dict] = []
    apps_map: dict[str, dict] = {}

    def _handle_file(fp: Path, folder_label: str, is_public: bool):
        if fp.name.lower() == 'desktop.ini' or fp.name.startswith('.'):
            return
        ext = fp.suffix.lower()
        if ext in ('.lnk', '.url'):
            if ext == '.url' and _is_broken_url_shortcut(fp):
                return
            stem = fp.stem
            key = stem.lower()
            if key not in apps_map or not is_public:
                apps_map[key] = {
                    'name': stem,
                    'ext': ext,
                    'category': _classify_desktop_app(stem, folder_label),
                    'folder': '公共桌面' if is_public else (folder_label or '桌面根层'),
                    'path': str(fp),
                }
        else:
            try:
                st = fp.stat()
                files.append({
                    'name': fp.name,
                    'ext': ext or '',
                    'folder': folder_label or '桌面根层',
                    'size': int(st.st_size),
                    'mtime': int(st.st_mtime),
                    'path': str(fp),
                })
            except OSError:
                pass

    if USER_DESKTOP.is_dir():
        for entry in sorted(_safe_iterdir(USER_DESKTOP), key=lambda x: x.name.lower()):
            if entry.name.lower() == 'desktop.ini':
                continue
            if entry.is_dir():
                children = [c for c in _safe_iterdir(entry) if c.name.lower() != 'desktop.ini']
                folders.append({
                    'name': entry.name,
                    'path': str(entry),
                    'count': len(children),
                })
                for sub in sorted(children, key=lambda x: x.name.lower()):
                    if sub.is_file():
                        _handle_file(sub, entry.name, False)
            elif entry.is_file():
                _handle_file(entry, '', False)

    if PUBLIC_DESKTOP.is_dir():
        for entry in sorted(_safe_iterdir(PUBLIC_DESKTOP), key=lambda x: x.name.lower()):
            if entry.is_file():
                _handle_file(entry, '', True)

    def _walk_start_menu(dir_path: Path):
        for entry in sorted(_safe_iterdir(dir_path), key=lambda x: x.name.lower()):
            if entry.is_dir():
                if entry.name.lower() in _START_MENU_SKIP_DIRS:
                    continue
                _walk_start_menu(entry)
            elif entry.is_file():
                if entry.name.lower() == 'desktop.ini' or entry.name.startswith('.'):
                    continue
                ext = entry.suffix.lower()
                if ext not in ('.lnk', '.url'):
                    continue
                if ext == '.url' and _is_broken_url_shortcut(entry):
                    continue
                stem = entry.stem.strip()
                if not stem or _START_MENU_SKIP_RE.search(stem):
                    continue
                key = stem.lower()
                if key not in apps_map:
                    apps_map[key] = {
                        'name': stem,
                        'ext': ext,
                        'category': _classify_desktop_app(stem, '开始菜单'),
                        'folder': '开始菜单',
                        'path': str(entry),
                    }

    for sm_root in (USER_START_MENU, PUBLIC_START_MENU):
        if sm_root.is_dir():
            _walk_start_menu(sm_root)

    files.sort(key=lambda x: x['mtime'], reverse=True)
    apps = sorted(apps_map.values(), key=lambda x: (x['category'], x['name'].lower()))
    return {'folders': folders, 'files': files, 'apps': apps}


def _desktop_path_allowed(target_path: str) -> Path:
    raw = str(target_path or '').strip()
    if not raw:
        raise ValueError('路径不能为空')
    p = Path(raw).resolve()
    roots = [d.resolve() for d in (USER_DESKTOP, PUBLIC_DESKTOP, USER_START_MENU, PUBLIC_START_MENU) if d.exists()]
    if not any(p == r or r in p.parents for r in roots):
        raise ValueError('仅允许访问桌面或开始菜单目录内的项目')
    if not p.exists():
        raise ValueError(f'文件或文件夹不存在：{p.name}')
    return p


class _SHFILEINFOW(ctypes.Structure):
    _fields_ = [
        ('hIcon', ctypes.c_void_p),
        ('iIcon', ctypes.c_int),
        ('dwAttributes', ctypes.c_uint32),
        ('szDisplayName', ctypes.c_wchar * 260),
        ('szTypeName', ctypes.c_wchar * 80),
    ]


def _hicon_to_png(hicon: int, size: int = 32) -> bytes | None:
    if not hicon or os.name != 'nt':
        return None
    import win32con
    import win32gui
    import win32ui
    from PIL import Image

    screen_dc = win32gui.GetDC(0)
    sdc = None
    dc_blk = None
    dc_wht = None
    bmp_blk = None
    bmp_wht = None
    try:
        sdc = win32ui.CreateDCFromHandle(screen_dc)
        dc_blk = sdc.CreateCompatibleDC()
        dc_wht = sdc.CreateCompatibleDC()
        bmp_blk = win32ui.CreateBitmap()
        bmp_blk.CreateCompatibleBitmap(sdc, size, size)
        bmp_wht = win32ui.CreateBitmap()
        bmp_wht.CreateCompatibleBitmap(sdc, size, size)
        old_blk = dc_blk.SelectObject(bmp_blk)
        old_wht = dc_wht.SelectObject(bmp_wht)
        try:
            dc_blk.FillSolidRect((0, 0, size, size), 0x000000)
            dc_wht.FillSolidRect((0, 0, size, size), 0xFFFFFF)
            win32gui.DrawIconEx(dc_blk.GetSafeHdc(), 0, 0, hicon, size, size, 0, 0, win32con.DI_NORMAL)
            win32gui.DrawIconEx(dc_wht.GetSafeHdc(), 0, 0, hicon, size, size, 0, 0, win32con.DI_NORMAL)
            buf_b = bmp_blk.GetBitmapBits(True)
            buf_w = bmp_wht.GetBitmapBits(True)
        finally:
            dc_blk.SelectObject(old_blk)
            dc_wht.SelectObject(old_wht)

        out = bytearray(size * size * 4)
        non_empty = 0
        for i in range(0, len(out), 4):
            bb, bg, br = buf_b[i], buf_b[i + 1], buf_b[i + 2]
            wb, wg, wr = buf_w[i], buf_w[i + 1], buf_w[i + 2]
            diff = max(wr - br, wg - bg, wb - bb)
            alpha = max(0, min(255, 255 - diff))
            if alpha > 0:
                non_empty += 1
                if alpha == 255:
                    r, g, b = br, bg, bb
                else:
                    r = min(255, (br * 255) // alpha)
                    g = min(255, (bg * 255) // alpha)
                    b = min(255, (bb * 255) // alpha)
            else:
                r = g = b = 0
            out[i], out[i + 1], out[i + 2], out[i + 3] = r, g, b, alpha

        if non_empty < 4:
            return None
        img = Image.frombytes('RGBA', (size, size), bytes(out))
        bio = io.BytesIO()
        img.save(bio, format='PNG', optimize=True)
        return bio.getvalue()
    except Exception:
        return None
    finally:
        for obj in (bmp_blk, bmp_wht, dc_blk, dc_wht):
            if obj is not None:
                try:
                    obj.DeleteObject() if hasattr(obj, 'DeleteObject') else obj.DeleteDC()
                except Exception:
                    pass
        if screen_dc:
            try:
                win32gui.ReleaseDC(0, screen_dc)
            except Exception:
                pass


def _extract_hicon_from_source(src_path: str, idx: int = 0) -> bytes | None:
    if not src_path or os.name != 'nt':
        return None
    import pythoncom
    import win32gui
    from PIL import Image

    ext = Path(src_path).suffix.lower()
    if ext in ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.ico') and os.path.isfile(src_path):
        try:
            with Image.open(src_path) as im:
                im = im.convert('RGBA')
                im.thumbnail((64, 64), Image.LANCZOS)
                bio = io.BytesIO()
                im.save(bio, format='PNG', optimize=True)
                return bio.getvalue()
        except Exception:
            pass

    if os.path.exists(src_path):
        try:
            large, small = win32gui.ExtractIconEx(src_path, idx, 1)
            for h in small:
                win32gui.DestroyIcon(h)
            if large:
                hicon = large[0]
                for h in large[1:]:
                    win32gui.DestroyIcon(h)
                try:
                    png = _hicon_to_png(hicon, 32)
                    if png:
                        return png
                finally:
                    win32gui.DestroyIcon(hicon)
        except Exception:
            pass

    pythoncom.CoInitialize()
    try:
        shfi = _SHFILEINFOW()
        shell32 = ctypes.windll.shell32
        shell32.SHGetFileInfoW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(_SHFILEINFOW), ctypes.c_uint32, ctypes.c_uint32
        ]
        shell32.SHGetFileInfoW.restype = ctypes.c_size_t
        flags = 0x000000100 | 0x000000000  # SHGFI_ICON | SHGFI_LARGEICON
        if not os.path.exists(src_path):
            flags |= 0x000000010  # SHGFI_USEFILEATTRIBUTES
        if shell32.SHGetFileInfoW(src_path, 0x80, ctypes.byref(shfi), ctypes.sizeof(shfi), flags) and shfi.hIcon:
            try:
                return _hicon_to_png(shfi.hIcon, 32)
            finally:
                win32gui.DestroyIcon(shfi.hIcon)
        return None
    finally:
        pythoncom.CoUninitialize()


def _resolve_shortcut_icon_source(p: Path) -> list[tuple[str, int]]:
    candidates: list[tuple[str, int]] = []
    ext = p.suffix.lower()
    if ext == '.lnk':
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            ws = win32com.client.Dispatch('WScript.Shell')
            sc = ws.CreateShortcut(str(p))
            iloc = os.path.expandvars(str(sc.IconLocation or '')).strip()
            target = os.path.expandvars(str(sc.TargetPath or '')).strip()
            if iloc:
                parts = iloc.rsplit(',', 1)
                ip = parts[0].strip().strip('"')
                try:
                    idx = int(parts[1].strip()) if len(parts) > 1 else 0
                except ValueError:
                    idx = 0
                if ip and os.path.exists(ip):
                    candidates.append((ip, idx))
            if target and os.path.exists(target):
                candidates.append((target, 0))
        except Exception:
            pass
        finally:
            pythoncom.CoUninitialize()
    elif ext == '.url':
        try:
            raw_bytes = p.read_bytes()
            text = None
            for enc in ('utf-8-sig', 'utf-8', 'gbk', 'mbcs'):
                try:
                    text = raw_bytes.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if text:
                icon_file = ''
                icon_idx = 0
                for line in text.splitlines():
                    line = line.strip()
                    low = line.lower()
                    if low.startswith('iconfile='):
                        icon_file = os.path.expandvars(line.split('=', 1)[1].strip().strip('"'))
                    elif low.startswith('iconindex='):
                        try:
                            icon_idx = int(line.split('=', 1)[1].strip())
                        except ValueError:
                            icon_idx = 0
                if icon_file and os.path.exists(icon_file):
                    candidates.append((icon_file, icon_idx))
        except Exception:
            pass
    candidates.append((str(p), 0))
    return candidates


def _find_seelen_icon(stems: list[str]) -> bytes | None:
    if not SEELEN_ICON_PACK.is_dir():
        return None
    for st in stems:
        clean = st.strip()
        if not clean:
            continue
        for pat in (f'{clean}.webp', f'{clean}_*.webp'):
            matches = sorted(SEELEN_ICON_PACK.glob(pat))
            if matches:
                try:
                    return matches[0].read_bytes()
                except OSError:
                    pass
    return None


def extract_desktop_icon(target_path: str) -> tuple[bytes, str] | None:
    p = _desktop_path_allowed(target_path)
    st = p.stat()
    cache_key = hashlib.sha1(f'{p}|{st.st_mtime_ns}'.encode('utf-8')).hexdigest()
    ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for ext, mime in (('.png', 'image/png'), ('.webp', 'image/webp')):
        cp = ICON_CACHE_DIR / f'{cache_key}{ext}'
        if cp.is_file():
            return cp.read_bytes(), mime

    sources = _resolve_shortcut_icon_source(p)
    for src, idx in sources:
        png = _extract_hicon_from_source(src, idx)
        if png:
            (ICON_CACHE_DIR / f'{cache_key}.png').write_bytes(png)
            return png, 'image/png'

    stems = [p.stem] + [Path(s).stem for s, _ in sources if s]
    webp = _find_seelen_icon(stems)
    if webp:
        (ICON_CACHE_DIR / f'{cache_key}.webp').write_bytes(webp)
        return webp, 'image/webp'
    return None


def open_desktop_item(target_path: str, reveal: bool = False) -> str:
    p = _desktop_path_allowed(target_path)
    if reveal:
        subprocess.Popen(f'explorer.exe /select,"{p}"', close_fds=True)  # 整串传：带逗号的文件名要包引号，列表传参会被二次转义
        return f'已在资源管理器定位 {p.name}'
    os.startfile(str(p))
    return f'已打开 {p.name}'


_STEAM_CACHE = {'ts': 0.0, 'games': [], 'epic_games': []}
_STEAM_LOCK = threading.Lock()
_STEAM_TTL = 600.0
STEAM_IGNORE_APPIDS = {'228980'}
_EPIC_MANIFESTS_DIR = Path(os.environ.get('PROGRAMDATA', r'C:\ProgramData')) / 'Epic' / 'EpicGamesLauncher' / 'Data' / 'Manifests'
_STEAM_ROOT_CANDIDATES = [
    Path(r'D:\Games\Steam'),
    Path(r'D:\games\steam'),
    Path(r'C:\Program Files (x86)\Steam'),
    Path(r'D:\Steam'),
]


def _find_steam_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path):
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        key = str(rp).lower()
        if key not in seen and (rp / 'steamapps').is_dir():
            seen.add(key)
            roots.append(rp)

    for c in _STEAM_ROOT_CANDIDATES:
        _add(c)
    for base in list(roots):
        vdf = base / 'steamapps' / 'libraryfolders.vdf'
        if vdf.is_file():
            try:
                txt = vdf.read_text(encoding='utf-8', errors='ignore')
                for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
                    raw = m.group(1).replace('\\\\', '\\')
                    _add(Path(raw))
            except OSError:
                pass
    return roots


def _find_steam_cover_path(appid: str, roots: list[Path] | None = None) -> Path | None:
    if not appid or not appid.isdigit():
        return None
    scan_roots = roots if roots is not None else _find_steam_roots()
    prefer_names = (
        'header_schinese.jpg',
        'header.jpg',
        'library_header_schinese.jpg',
        'library_header.jpg',
        'library_hero_schinese.jpg',
        'library_hero.jpg',
    )
    for root in scan_roots:
        lc = root / 'appcache' / 'librarycache'
        if not lc.is_dir():
            continue
        sub = lc / appid
        if sub.is_dir():
            sized = [(p, p.stat().st_size) for p in sub.rglob('*') if p.is_file() and p.suffix.lower() in ('.jpg', '.jpeg', '.png')]
            files = [(p, sz) for p, sz in sized if sz > 1500]
            if files:
                by_name = {p.name.lower(): p for p, _ in files}
                for pname in prefer_names:
                    if pname in by_name:
                        return by_name[pname]
                return max(files, key=lambda x: x[1])[0]
        legacy = lc / f'{appid}_header.jpg'
        if legacy.is_file():
            return legacy
    return None


def _scan_epic_games() -> list[dict]:
    if not _EPIC_MANIFESTS_DIR.is_dir():
        return []
    out: list[dict] = []
    for item_file in sorted(_EPIC_MANIFESTS_DIR.glob('*.item')):
        try:
            d = json.loads(item_file.read_text(encoding='utf-8', errors='ignore'))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        install_loc = str(d.get('InstallLocation') or '').strip()
        if not install_loc or not os.path.isdir(install_loc):
            continue
        launch_exe = str(d.get('LaunchExecutable') or '').strip()
        if launch_exe and not os.path.exists(os.path.join(install_loc, launch_exe)):
            continue
        ns = str(d.get('CatalogNamespace') or '').strip()
        cat_id = str(d.get('CatalogItemId') or '').strip()
        app_name = str(d.get('AppName') or '').strip()
        if not app_name:
            continue
        launch_uri = f'com.epicgames.launcher://apps/{ns}%3A{cat_id}%3A{app_name}?action=launch&silent=true' if (ns and cat_id) else f'com.epicgames.launcher://apps/{app_name}?action=launch&silent=true'
        out.append({
            'platform': 'epic',
            'appid': app_name,
            'name': str(d.get('DisplayName') or app_name).strip(),
            'size_bytes': int(d.get('InstallSize') or 0),
            'has_cover': False,
            'launch_uri': launch_uri,
        })
    return out


def scan_steam_games(force: bool = False) -> dict:
    with _STEAM_LOCK:
        now = time.time()
        if not force and _STEAM_CACHE['ts'] > 0 and (now - _STEAM_CACHE['ts']) < _STEAM_TTL:
            return {
                'games': list(_STEAM_CACHE['games']),
                'epic_games': list(_STEAM_CACHE['epic_games']),
                'scanned_at': int(_STEAM_CACHE['ts']),
                'cached': True,
            }
        roots = _find_steam_roots()
        games_map: dict[str, dict] = {}
        for root in roots:
            sa = root / 'steamapps'
            for mf in sa.glob('appmanifest_*.acf'):
                try:
                    txt = mf.read_text(encoding='utf-8', errors='ignore')
                except OSError:
                    continue
                aid_m = re.search(r'"appid"\s+"(\d+)"', txt)
                nm_m = re.search(r'"name"\s+"([^"]+)"', txt)
                if not aid_m or not nm_m:
                    continue
                aid = aid_m.group(1)
                name = nm_m.group(1).strip()
                if aid in STEAM_IGNORE_APPIDS or 'soundtrack' in name.lower():
                    continue
                sz_m = re.search(r'"SizeOnDisk"\s+"(\d+)"', txt)
                lu_m = re.search(r'"LastUpdated"\s+"(\d+)"', txt)
                size_bytes = int(sz_m.group(1)) if sz_m else 0
                last_updated = int(lu_m.group(1)) if lu_m else 0
                games_map[aid] = {
                    'platform': 'steam',
                    'appid': aid,
                    'name': name,
                    'size_bytes': size_bytes,
                    'last_updated': last_updated,
                    'has_cover': _find_steam_cover_path(aid, roots) is not None,
                    'library_root': str(root),
                }
        games = sorted(games_map.values(), key=lambda g: (g['last_updated'], g['size_bytes']), reverse=True)
        epic_games = _scan_epic_games()
        _STEAM_CACHE['ts'] = now
        _STEAM_CACHE['games'] = games
        _STEAM_CACHE['epic_games'] = epic_games
        return {'games': list(games), 'epic_games': list(epic_games), 'scanned_at': int(now), 'cached': False}


def launch_steam_game(appid: str = '', platform: str = 'steam', launch_uri: str = '') -> str:
    plat = str(platform or 'steam').strip().lower()
    if plat == 'epic':
        uri = str(launch_uri or '').strip()
        if not uri.startswith('com.epicgames.launcher://apps/') or any(c in uri for c in ('"', "'", '`', '\r', '\n')):
            raise ValueError('无效的 Epic 启动地址')
        os.startfile(uri)
        return '正在唤起 Epic 游戏'
    aid = str(appid or '').strip()
    if not aid.isdigit():
        raise ValueError('无效的 Steam AppID')
    os.startfile(f'steam://rungameid/{aid}')
    return f'正在唤起 Steam 游戏 (App {aid})'


_TELEMETRY_CACHE = {'ts': 0.0, 'data': None}
_TELEMETRY_LOCK = threading.Lock()
_TELEMETRY_TTL = 8.0


def collect_telemetry() -> dict:
    with _TELEMETRY_LOCK:
        now = time.time()
        if _TELEMETRY_CACHE['data'] is not None and (now - _TELEMETRY_CACHE['ts']) < _TELEMETRY_TTL:
            return dict(_TELEMETRY_CACHE['data'], cached=True)

        cpu_pct = 0.0
        mem_info = {'pct': 0, 'used_gb': 0.0, 'total_gb': 0.0}
        try:
            import psutil
            interval = 0.1 if _TELEMETRY_CACHE['data'] is None else None
            cpu_pct = round(float(psutil.cpu_percent(interval=interval)), 1)
            vm = psutil.virtual_memory()
            mem_info = {
                'pct': int(round(vm.percent)),
                'used_gb': round((vm.total - vm.available) / 1073741824, 1),
                'total_gb': round(vm.total / 1073741824, 1),
            }
        except Exception:
            pass

        gpu_info = None
        try:
            raw_gpu = subprocess.check_output(
                [
                    'nvidia-smi',
                    '--query-gpu=name,utilization.gpu,temperature.gpu,memory.used,memory.total',
                    '--format=csv,noheader,nounits',
                ],
                text=True,
                timeout=2.0,
                creationflags=NO_WINDOW,
            ).strip()
            if raw_gpu:
                parts = [x.strip() for x in raw_gpu.splitlines()[0].split(',')]
                if len(parts) >= 5:
                    short_name = parts[0].replace('NVIDIA GeForce ', '').strip()
                    gpu_info = {
                        'name': short_name,
                        'util_pct': int(float(parts[1])),
                        'temp_c': int(float(parts[2])),
                        'vram_used_gb': round(float(parts[3]) / 1024, 1),
                        'vram_total_gb': round(float(parts[4]) / 1024, 1),
                    }
        except Exception:
            gpu_info = None

        svcs = all_services_status()
        svcs_up = sum(1 for s in svcs if s['up'])
        svcs_total = len(svcs)

        proxy_info = {'up': False, 'node': '直连模式', 'mode': 'direct'}
        if 'proxy_panel' in SERVICES or port_open(7899):
            try:
                import urllib.request
                raw_px = urllib.request.urlopen('http://127.0.0.1:7899/api/state', timeout=1.2).read().decode('utf-8', 'ignore')
                px = json.loads(raw_px)
                core = px.get('core') or {}
                proxy_info = {
                    'up': bool(core.get('up')),
                    'node': str(px.get('now') or px.get('line') or '未选择节点'),
                    'mode': str(px.get('mode') or 'rule'),
                }
            except Exception:
                proxy_info = {'up': False, 'node': '未检测', 'mode': ''}

        tm_info = {'up': False, 'doing': 0, 'pending': 0, 'titles': []}
        try:
            import urllib.request
            raw_tm = urllib.request.urlopen('http://127.0.0.1:8801/api/board', timeout=1.2).read().decode('utf-8', 'ignore')
            tb = json.loads(raw_tm)
            tasks = tb.get('tasks') or []
            active = []
            doing_cnt = 0
            pending_cnt = 0
            for t in tasks:
                st = str(t.get('status') or '')
                if any(k in st for k in ('完成', '归档', '取消')):
                    continue
                if '进行' in st:
                    doing_cnt += 1
                    rank = 0
                elif '验收' in st:
                    pending_cnt += 1
                    rank = 1
                else:
                    pending_cnt += 1
                    rank = 2
                active.append((rank, str(t.get('title') or '').strip()))
            active.sort(key=lambda x: x[0])
            tm_info = {
                'up': True,
                'doing': doing_cnt,
                'pending': pending_cnt,
                'titles': [ttl for _, ttl in active[:2] if ttl],
            }
        except Exception:
            pass

        payload = {
            'ts': int(now),
            'cpu_pct': cpu_pct,
            'mem': mem_info,
            'gpu': gpu_info,
            'services': {'up': svcs_up, 'total': svcs_total},
            'proxy': proxy_info,
            'taskmirror': tm_info,
            'cached': False,
        }
        _TELEMETRY_CACHE['ts'] = now
        _TELEMETRY_CACHE['data'] = payload
        return dict(payload)



FZ_DIR = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Microsoft', 'PowerToys', 'FancyZones')


def _fz_secondary_layout(n: int):
    """副屏分区以 PowerToys FancyZones 为准：找应用中的「单列 n 行」自定义网格，返回 (全部自定义布局, 该布局)；没有就 (None, None)。"""
    # ponytail: 按“单列 n 行”认副屏布局，主屏也设同形布局时会混淆，需要时再按 monitor 名匹配
    try:
        data = json.load(open(os.path.join(FZ_DIR, 'custom-layouts.json'), encoding='utf-8'))
        customs = {c['uuid']: c for c in data['custom-layouts']}
        for a in json.load(open(os.path.join(FZ_DIR, 'applied-layouts.json'), encoding='utf-8'))['applied-layouts']:
            c = customs.get(a['applied-layout'].get('uuid'))
            info = (c or {}).get('info') or {}
            if info.get('columns') == 1 and len(info.get('rows-percentage') or []) == n:
                return data, c
    except Exception:
        pass
    return None, None


def fancyzones_rows(n: int):
    _, c = _fz_secondary_layout(n)
    return [r / 100 for r in c['info']['rows-percentage']] if c else None


def set_fancyzones_rows(ratios) -> bool:
    """把副屏拖动后的比例写回 FancyZones（它监听文件变化，已吸附窗口跟着变）。"""
    data, c = _fz_secondary_layout(len(ratios))
    if not c:
        return False
    old_rows = list(c['info']['rows-percentage'])
    rows = [max(1, round(float(r) * 100)) for r in ratios]
    rows[-1] = 10000 - sum(rows[:-1])  # FancyZones 要求总和正好 10000
    c['info']['rows-percentage'] = rows
    tmp = os.path.join(FZ_DIR, 'custom-layouts.json.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(FZ_DIR, 'custom-layouts.json'))
    _move_zone_windows(old_rows, rows)
    threading.Thread(target=_restart_powertoys, daemon=True).start()
    return True


def _restart_powertoys() -> None:
    """FancyZones 运行中不重载 custom-layouts.json，重启 PowerToys 让新分区生效（约 3 秒，期间拖窗口不吸附）。"""
    # ponytail: 整个 PowerToys 重启，别的模块也会闪断；找到 FancyZones 的重载消息后改为只通知它
    exe = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'PowerToys', 'PowerToys.exe')
    if not os.path.isfile(exe):
        return
    subprocess.run(['taskkill', '/F', '/IM', 'PowerToys.exe', '/IM', 'PowerToys.FancyZones.exe'],
                   capture_output=True, creationflags=0x08000000)
    time.sleep(1)
    subprocess.Popen([exe], creationflags=0x08000000, close_fds=True)


def _zone_bounds(top: int, height: int, rows) -> list:
    out, acc = [], 0
    for r in rows:
        out.append((top + round(height * acc / 10000), top + round(height * (acc + r) / 10000)))
        acc += r
    return out


def _move_zone_windows(old_rows, new_rows) -> None:
    """FancyZones 运行中不重载布局文件：把贴在旧分区上的窗口挪到新分区（保持窗口与分区的边框差）。"""
    u32 = ctypes.windll.user32
    W = ctypes.wintypes
    u32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # 物理像素坐标，副屏与主屏 DPI 不同
    host = u32.FindWindowW(None, 'WorkHubDesktopShell2')  # 副屏桌面层 = 副屏工作区
    if not host:
        return
    wa = W.RECT()
    u32.GetWindowRect(host, ctypes.byref(wa))
    old_z = _zone_bounds(wa.top, wa.bottom - wa.top, old_rows)
    new_z = _zone_bounds(wa.top, wa.bottom - wa.top, new_rows)
    tol = 16  # 窗口外框（DWM 隐形边框）与分区的误差
    moves = []

    def cb(hwnd, _):
        if hwnd == host or not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
            return True
        r = W.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(r))
        if abs(r.left - wa.left) > tol or abs(r.right - wa.right) > tol:
            return True
        for (ot, ob), (nt, nb) in zip(old_z, new_z):
            if abs(r.top - ot) <= tol and abs(r.bottom - ob) <= tol:
                moves.append((hwnd, r.left, nt + (r.top - ot), r.right - r.left, (nb + (r.bottom - ob)) - (nt + (r.top - ot))))
                break
        return True

    proc = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)(cb)
    u32.EnumWindows(proc, 0)
    for hwnd, x, y, w, h in moves:
        u32.SetWindowPos(hwnd, None, x, y, w, h, 0x0014)  # SWP_NOZORDER | SWP_NOACTIVATE


def workspace_payload():
    svcs = all_services_status()
    svc_map = {s['id']: s for s in svcs}
    customs = load_custom_entries()
    entries = []
    for e in BUILTIN_ENTRIES + customs:
        item = dict(e)
        if item.get('space') not in ('infra', 'studio', 'arcade', 'system'):
            item['space'] = 'studio'
        if not item.get('sub_group'):
            item['sub_group'] = 'Tech Projects'
        sid = item.get('service')
        item['up'] = True if not sid else bool(svc_map.get(sid, {}).get('up'))
        item['custom'] = e in customs
        entries.append(item)
    prefs = load_prefs()
    return {
        'greeting_name': str(LOCAL_CFG.get('greeting_name') or '').strip(),
        'spaces': SPACES,
        'entries': entries,
        'services': svcs,
        'workflows': WORKFLOWS,
        'scenes': SCENES,
        'boot_id': BOOT_ID,
        'active_scene': prefs.get('active_scene', 'all'),
        'local_apps': detect_local_apps(),
        'desktop_icons_hidden': get_desktop_icons_hidden(),
        'prefs': prefs,
        'autostart': get_autostart_enabled(),
        'secondary': LOCAL_CFG.get('secondary') or {'enabled': False, 'panes': []},
    }


def render_html() -> bytes:
    # 首屏直接按偏好渲染主题/缩放，避免刷新时先画亮色、等 /api/workspace 回来再切暗色的闪白
    prefs = load_prefs()
    theme = 'dark' if prefs.get('theme') == 'dark' else 'light'
    try:
        zoom = float(prefs.get('ui_zoom') or 1)
    except (TypeError, ValueError):
        zoom = 1.0
    html_tag = f'<html lang="zh-CN" data-theme="{theme}"' + (f' style="zoom: {zoom:g}"' if zoom != 1 else '')
    return PAGE.read_text(encoding='utf-8').replace('<html lang="zh-CN" data-theme="light"', html_tag, 1).replace('__TOKEN__', TOKEN).replace('__BOOT_ID__', BOOT_ID).encode('utf-8')


def serve_mounted_file(handler: BaseHTTPRequestHandler, mount_name: str, rel_path: str):
    base = STATIC_MOUNTS.get(mount_name)
    if not base or not base.exists():
        return handler.reply(404, {'error': 'mount not found'})
    clean_rel = urllib.parse.unquote(rel_path).lstrip('/')
    if not clean_rel:
        clean_rel = 'index.html'
    target = (base / clean_rel).resolve()
    try:
        target.relative_to(base.resolve())
    except ValueError:
        return handler.reply(403, {'error': 'forbidden path'})
    if target.is_dir():
        target = target / 'index.html'
    if not target.is_file():
        return handler.reply(404, {'error': 'file not found'})
    ctype, _ = mimetypes.guess_type(str(target))
    ctype = ctype or 'application/octet-stream'
    data = target.read_bytes()
    handler.send_response(200)
    handler.send_header('Content-Type', ctype + ('; charset=utf-8' if ctype.startswith('text/') or ctype in ('application/javascript', 'application/json') else ''))
    handler.send_header('Cache-Control', 'no-cache')
    handler.send_header('Content-Length', str(len(data)))
    try:
        handler.end_headers()
        handler.wfile.write(data)
    except OSError:
        pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code: int, data, ctype: str = 'application/json', cache: str = 'no-store'):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype if ctype.startswith('image/') else ctype + '; charset=utf-8')
        self.send_header('Cache-Control', cache)
        self.send_header('Content-Length', str(len(body)))
        try:
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def trusted(self, mutating: bool) -> bool:
        if self.headers.get('Host') not in (f'127.0.0.1:{PORT}', f'localhost:{PORT}'):
            return False
        return not mutating or secrets.compare_digest(self.headers.get('X-Token') or '', TOKEN)

    def do_GET(self):
        try:
            self._do_get()
        except Exception as e:  # 与 do_POST 一致兜底：别让前端拿到裸断连接
            self.reply(500, {'error': str(e)})

    def _do_get(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if not self.trusted(False):
            return self.reply(403, {'error': 'rejected'})
        # 挂载的本地静态站点放到 localhost 源、工作台本体留在 127.0.0.1 源：两者跨源，
        # 挂载页里的脚本就读不到主页面内联的 TOKEN（否则同源 fetch('/') 即可拿 TOKEN 调全部写接口）
        on_mount_origin = self.headers.get('Host') == f'localhost:{PORT}'
        if path.startswith('/mount/') != on_mount_origin:
            self.send_response(302)
            self.send_header('Location', f"http://{'localhost' if not on_mount_origin else '127.0.0.1'}:{PORT}{self.path}")
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if path in ('/', '/index.html'):
            return self.reply(200, render_html(), 'text/html')
        if path == '/favicon.png' and FAVICON_PNG.is_file():
            return self.reply(200, FAVICON_PNG.read_bytes(), 'image/png')
        if path == '/workhub.ico' and WORKHUB_ICO.is_file():
            return self.reply(200, WORKHUB_ICO.read_bytes(), 'image/x-icon')
        if path == '/api/screen2/layout':
            sec = LOCAL_CFG.get('secondary') or {}
            return self.reply(200, {'ratios': fancyzones_rows(len(sec.get('panes') or []))})
        if path == '/api/boot':
            return self.reply(200, {'boot_id': BOOT_ID})
        if path == '/api/workspace':
            return self.reply(200, workspace_payload())
        if path == '/api/telemetry':
            return self.reply(200, collect_telemetry())
        if path == '/api/services':
            return self.reply(200, all_services_status())
        if path == '/api/desktop/items':
            return self.reply(200, scan_desktop_items())
        if path == '/api/arcade/games':
            qs = urllib.parse.parse_qs(parsed.query)
            # 全量重扫有磁盘开销：要求 X-Token，防外部网页 <img src=...?refresh=1> 反复触发
            force = (qs.get('refresh') or ['0'])[0] in ('1', 'true', 'yes') and self.trusted(True)
            return self.reply(200, scan_steam_games(force=force))
        if path == '/api/cli/profiles':
            return self.reply(200, cli_profiles.get_state())
        if path == '/api/cli/profiles/models':
            if not self.trusted(True):  # 会带着 API Key 对外发请求
                return self.reply(403, {'error': 'rejected'})
            pid = (urllib.parse.parse_qs(parsed.query).get('id') or [''])[0]
            try:
                return self.reply(200, cli_profiles.list_models(pid))
            except ValueError as e:
                return self.reply(400, {'error': str(e)})
        if path == '/api/arcade/steam-cover':
            qs = urllib.parse.parse_qs(parsed.query)
            appid = (qs.get('appid') or [''])[0].strip()
            if not appid.isdigit():
                return self.reply(400, {'error': 'invalid appid'})
            cp = _find_steam_cover_path(appid)
            if not cp or not cp.is_file():
                return self.reply(404, {'error': 'cover not found'})
            mime = 'image/png' if cp.suffix.lower() == '.png' else 'image/jpeg'
            return self.reply(200, cp.read_bytes(), mime, 'public, max-age=86400')
        if path == '/api/desktop/icon':
            qs = urllib.parse.parse_qs(parsed.query)
            target = (qs.get('path') or [''])[0]
            try:
                res = extract_desktop_icon(target)
            except ValueError as e:
                return self.reply(403, {'error': str(e)})
            except Exception:
                res = None
            if not res:
                return self.reply(404, {'error': 'icon not found'})
            data, mime = res
            return self.reply(200, data, mime, 'public, max-age=86400')
        if path.startswith('/mount/'):
            rest = path[len('/mount/'):]
            parts = rest.split('/', 1)
            mount_name = parts[0]
            rel_path = parts[1] if len(parts) > 1 else 'index.html'
            return serve_mounted_file(self, mount_name, rel_path)
        return self.reply(404, {'error': 'not found'})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if not self.trusted(True):
            return self.reply(403, {'error': 'rejected'})
        length = self.headers.get('Content-Length') or '0'
        if not length.isdigit() or int(length) > 1 << 20:
            return self.reply(400, {'error': 'invalid Content-Length'})
        try:
            body = json.loads(self.rfile.read(int(length)) or b'{}') or {}
        except ValueError:
            return self.reply(400, {'error': 'invalid JSON'})
        if not isinstance(body, dict):
            return self.reply(400, {'error': 'JSON body must be an object'})
        try:
            if path == '/api/screen2/layout':
                return self.reply(200, {'ok': set_fancyzones_rows(body.get('ratios') or [])})
            if path == '/api/service/start':
                res = start_service(str(body.get('id') or ''))
                return self.reply(200, {'result': res, 'workspace': workspace_payload()})
            if path == '/api/service/stop':
                res = stop_service(str(body.get('id') or ''))
                return self.reply(200, {'result': res, 'workspace': workspace_payload()})
            if path == '/api/workflow/run':
                wf_id = str(body.get('id') or '')
                wf = next((w for w in WORKFLOWS if w['id'] == wf_id), None)
                if not wf:
                    raise ValueError(f'未知工作流：{wf_id}')
                results = []
                for sid in wf['services']:
                    try:
                        results.append(start_service(sid))
                    except Exception as e:
                        results.append({'id': sid, 'up': False, 'msg': str(e)})
                return self.reply(200, {'workflow': wf, 'results': results, 'workspace': workspace_payload()})
            if path == '/api/entries/add':
                name = str(body.get('name') or '').strip()
                url = str(body.get('url') or '').strip()
                space = str(body.get('space') or 'studio').strip().lower()
                if space not in ('infra', 'studio', 'arcade', 'system'):
                    space = 'studio'
                sub_group = str(body.get('sub_group') or 'Tech Projects').strip() or 'Tech Projects'
                group = str(body.get('group') or sub_group).strip()
                subtitle = str(body.get('subtitle') or url).strip()
                if not name or not url:
                    raise ValueError('名称和网址不能为空')
                if not (url.startswith('http://') or url.startswith('https://') or url.startswith('/')):
                    url = 'http://' + url
                cid = 'custom-' + secrets.token_hex(4)
                with _FILE_LOCK:
                    customs = load_custom_entries()
                    customs.append({
                        'id': cid, 'space': space, 'sub_group': sub_group,
                        'group': group, 'name': name, 'subtitle': subtitle,
                        'url': url, 'service': None, 'icon': 'link', 'keywords': f'{name} {space} {sub_group} {url}',
                    })
                    save_custom_entries(customs)
                return self.reply(200, {'id': cid, 'workspace': workspace_payload()})
            if path == '/api/entries/remove':
                cid = str(body.get('id') or '')
                with _FILE_LOCK:
                    save_custom_entries([c for c in load_custom_entries() if c.get('id') != cid])
                return self.reply(200, {'workspace': workspace_payload()})
            if path == '/api/prefs':
                return self.reply(200, save_prefs(body))
            if path == '/api/scene/switch':
                res = switch_scene(str(body.get('id') or 'all'), bool(body.get('auto_manage', False)))
                return self.reply(200, res)
            if path == '/api/app/launch':
                msg = launch_local_app(str(body.get('id') or ''))
                return self.reply(200, {'ok': True, 'msg': msg, 'workspace': workspace_payload()})
            if path == '/api/desktop/icons':
                hidden = set_desktop_icons_hidden(bool(body.get('hidden')))
                return self.reply(200, {'hidden': hidden, 'workspace': workspace_payload()})
            if path == '/api/desktop/open':
                msg = open_desktop_item(str(body.get('path') or ''), bool(body.get('reveal', False)))
                return self.reply(200, {'ok': True, 'msg': msg})
            if path == '/api/arcade/launch':
                msg = launch_steam_game(
                    appid=str(body.get('appid') or ''),
                    platform=str(body.get('platform') or 'steam'),
                    launch_uri=str(body.get('launch_uri') or ''),
                )
                return self.reply(200, {'ok': True, 'msg': msg})
            if path == '/api/autostart':
                enabled = set_autostart_enabled(bool(body.get('enabled')))
                return self.reply(200, {'autostart': enabled, 'workspace': workspace_payload()})
            if path == '/api/cli/profiles/save':
                return self.reply(200, cli_profiles.save_profile(body))
            if path == '/api/cli/profiles/delete':
                return self.reply(200, cli_profiles.delete_profile(str(body.get('id') or '')))
            if path == '/api/cli/profiles/apply':
                return self.reply(200, cli_profiles.apply_profile(str(body.get('id') or '')))
            if path == '/api/cli/profiles/test':
                return self.reply(200, cli_profiles.test_profile(str(body.get('id') or '')))
            if path == '/api/cli/profiles/reveal':
                return self.reply(200, cli_profiles.reveal_key(str(body.get('id') or '')))
            if path == '/api/workhub/restart':
                return self.reply(200, restart_workhub())
            return self.reply(404, {'error': 'not found'})
        except ValueError as e:
            return self.reply(400, {'error': str(e)})
        except Exception as e:
            return self.reply(500, {'error': str(e)})


def restart_workhub():
    """极速重启：只换 Python 服务 + 托盘进程，桌面层 WebView2 保留，页面检测到新 BOOT_ID 后自刷新。"""
    global RESTARTING
    with _RESTART_LOCK:
        if RESTARTING:
            return {'ok': True, 'msg': '重启已在进行中…'}
        RESTARTING = True
    # 先拉起新进程（与旧进程退出并行加载），它会等本进程退出后再绑定端口；
    # 走 _spawn_detached 以脱离父进程 Job，否则父进程退出时新进程可能被一并结束。
    # 拉起失败就别退出旧进程，否则 WorkHub 整体下线
    try:
        _spawn_detached([PYTHONW_EXE, str(HERE / 'tray.py'), '--restart', f'--pid={os.getpid()}'], cwd=str(HERE))
    except Exception as e:
        RESTARTING = False
        raise RuntimeError(f'拉起新进程失败，已取消重启：{e}') from e

    def _do_restart():
        time.sleep(0.08)  # 让 HTTP 响应先发出去
        try:
            tray_hwnd = ctypes.windll.user32.FindWindowW('WorkHubTrayWindowClass', 'WorkHubTrayHost')
            if tray_hwnd:
                ctypes.windll.user32.PostMessageW(tray_hwnd, 0x0010, 0, 0)
            else:
                time.sleep(0.1)
                os._exit(0)
        except Exception:
            pass

    threading.Thread(target=_do_restart, daemon=True).start()
    return {'ok': True, 'msg': '正在重启 WorkHub 服务…'}


def open_app_window(query: str = ''):
    target_url = URL + (('?' + query.lstrip('?')) if query else '')
    browser = next((p for p in CHROME_CANDIDATES if os.path.exists(p)), None)
    if browser:
        APP_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        cmd = [
            browser,
            f'--app={target_url}',
            f'--user-data-dir={APP_PROFILE_DIR}',
            '--window-size=1480,940',
            '--no-first-run',
            '--no-default-browser-check',
        ]
        subprocess.Popen(cmd, close_fds=True)
    else:
        webbrowser.open(target_url)


def start_detached(launch_app=False):
    _spawn_detached([PYTHON_EXE, str(__file__)], cwd=str(HERE), log_path=str(LOG_FILE))
    if not _wait_port(PORT, True, 10.0):
        sys.exit(f'workhub failed to start on {PORT}, see {LOG_FILE}')
    print(f'WorkHub running at {URL}')
    if launch_app:
        open_app_window()


def stop_server():
    pid = None
    if PID_FILE.is_file():
        try:
            pid = int(PID_FILE.read_text().strip())
        except Exception:
            pass
    if not pid or _pid_image(pid) not in PYTHON_IMAGES:  # PID 文件过期（PID 已被复用）就按端口反查
        pid = _pid_listening_on(PORT)
    kill_pid_if(pid, PYTHON_IMAGES)
    if _wait_port(PORT, False, 8.0):
        print('WorkHub stopped')
    else:
        sys.exit(f'Port {PORT} still active')


class WorkHubHTTPServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 允许新旧两个进程同时监听同一端口（请求会落到旧进程、拿到旧 TOKEN），
    # 改用 SO_EXCLUSIVEADDRUSE：旧进程未释放时新进程绑定直接失败，释放后（含 TIME_WAIT）可立即重绑
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


SAG_CODE_JS = '/__workhub_sag_code.js'


def _sag_web_code() -> str:
    # 访问码每次 `sag api web start` 都会重新生成，网页存的旧码随之失效 → 每次都弹输入框；这里现取现填
    try:
        r = subprocess.run([SAG_EXE, 'api', 'web', 'code'], capture_output=True, timeout=8, creationflags=NO_WINDOW)
        return r.stdout.decode('utf-8', 'ignore').strip() if r.returncode == 0 else ''
    except Exception:
        return ''


class SagEmbedProxyHandler(BaseHTTPRequestHandler):
    """Loopback-only transparent reverse proxy (24682 -> 24681) that allows WorkHub (9000) to embed SAG Wiki."""
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def _forward(self):
        # 与 9000 同款 Host 白名单：否则 DNS rebinding 的网页可借本代理（它会改写 Host）读 SAG 里的本地文档
        if self.headers.get('Host') not in (f'127.0.0.1:{SAG_EMBED_PORT}', f'localhost:{SAG_EMBED_PORT}'):
            self.send_error(403)
            return
        if self.path == SAG_CODE_JS:  # 只经本 loopback 代理（Host 白名单已挡 DNS rebinding）下发，同源脚本才读得到
            js = f'try{{localStorage.setItem("sag.web.code",{json.dumps(_sag_web_code())})}}catch(e){{}}'.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/javascript; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(js)))
            self.end_headers()
            self.wfile.write(js)
            return
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length > 0 else None
        fwd_headers = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in ('host', 'connection', 'accept-encoding'):
                continue
            if kl in ('origin', 'referer'):
                v = v.replace(f'127.0.0.1:{SAG_EMBED_PORT}', '127.0.0.1:24681').replace(f'localhost:{SAG_EMBED_PORT}', '127.0.0.1:24681')
            fwd_headers[k] = v
        fwd_headers['Host'] = '127.0.0.1:24681'
        fwd_headers['Connection'] = 'close'

        conn = http.client.HTTPConnection('127.0.0.1', 24681, timeout=180)
        headers_sent = False
        try:
            conn.request(self.command, self.path, body=body, headers=fwd_headers)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            is_sse = 'text/event-stream' in (resp.getheader('Content-Type') or '').lower()
            skip_hdrs = {'transfer-encoding', 'connection', 'x-frame-options'}
            is_html = 'text/html' in (resp.getheader('Content-Type') or '').lower()
            if is_sse or (is_html and self.command != 'HEAD'):
                skip_hdrs.add('content-length')
            for k, v in resp.getheaders():
                kl = k.lower()
                if kl in skip_hdrs:
                    continue
                if kl == 'content-security-policy':
                    v = re.sub(
                        r"frame-ancestors\s+[^;]+",
                        f"frame-ancestors 'self' http://127.0.0.1:{PORT} http://localhost:{PORT}",
                        v,
                        flags=re.I,
                    )
                self.send_header(k, v)
            self.send_header('Connection', 'close')
            if is_sse:
                self.end_headers()
                headers_sent = True
                while True:
                    chunk = resp.read1(4096)  # read1 有多少回多少；read(n) 会攒满 n 字节才返回，流式输出变成一顿一顿
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:
                data = resp.read()
                if is_html and self.command != 'HEAD':  # 在页面模块脚本之前先写入当前访问码，免去手输
                    data = data.replace(b'<head>', f'<head><script src="{SAG_CODE_JS}"></script>'.encode(), 1)
                    self.send_header('Content-Length', str(len(data)))
                elif not resp.getheader('Content-Length'):
                    self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                headers_sent = True
                self.wfile.write(data)
        except Exception as e:
            if headers_sent:  # 响应已开头（如 SSE 中途断开），再发 502 只会往流里塞垃圾
                return
            msg = f'SAG embed bridge error: {e}'.encode('utf-8')
            self.send_response(502)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Content-Length', str(len(msg)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(msg)
        finally:
            conn.close()

    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_DELETE = _forward
    do_PATCH = _forward
    do_OPTIONS = _forward
    do_HEAD = _forward


def start_sag_embed_proxy():
    try:  # 直接尝试独占绑定，比 port_open 探测快（Windows 连空闲端口要等满 0.35s 超时）
        srv = WorkHubHTTPServer(('127.0.0.1', SAG_EMBED_PORT), SagEmbedProxyHandler)
    except OSError:
        return None
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def _prune_icon_cache(max_age_days: int = 30):
    cutoff = time.time() - max_age_days * 86400
    for f in ICON_CACHE_DIR.glob('*') if ICON_CACHE_DIR.is_dir() else ():
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def start_servers_in_threads():
    threading.Thread(target=_prune_icon_cache, daemon=True).start()
    embed_srv = start_sag_embed_proxy()
    main_srv = WorkHubHTTPServer(('127.0.0.1', PORT), Handler)  # 绑定失败直接抛，不留过期 PID 文件
    _write_pid_file()
    t = threading.Thread(target=main_srv.serve_forever, daemon=True)
    t.start()
    return main_srv, embed_srv


def main():
    args = sys.argv[1:]
    if '-h' in args or '--help' in args:
        return print(__doc__)
    if '--stop' in args:
        return stop_server()
    if port_open(PORT):
        print(f'WorkHub already running at {URL}')
        if '--app' in args:
            open_app_window()
        elif '--open' in args:
            webbrowser.open(URL)
        return
    if '--start' in args:
        return start_detached(launch_app='--app' in args)

    try:
        main_srv, _ = start_servers_in_threads()
    except OSError as e:
        sys.exit(f'WorkHub 无法监听 {PORT}：{e}')
    if '--app' in args:
        threading.Timer(0.5, open_app_window).start()
    elif '--open' in args:
        threading.Timer(0.5, webbrowser.open, (URL,)).start()
    print(f'WorkHub listening on {URL}', flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        main_srv.shutdown()
        print('WorkHub stopped')
    finally:
        clear_pid_file()


if __name__ == '__main__':
    main()
