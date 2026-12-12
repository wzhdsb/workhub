# WorkHub — Portable Windows Personal PC OS & Workflow Hub

将系统桌面软件、桌面文档、本地 Steam 游戏库、硬件遥测、AI 任务看板（内置 `TaskMirror` 子模块）以及自定义本地 Web 工作流统一整合进一个**可置底交互式桌面壳 + 无地址栏工作台**（`http://127.0.0.1:9000`）。

---

## 新 Windows 电脑一键部署

### 环境前提
- Windows 10 / 11（64 位，Windows 11 原生内置 Edge WebView2；Windows 10 如未安装需先安装 Microsoft Edge WebView2 Runtime）
- Python 3.10+
- 可选配套：**Seelen UI**（安装后顶部状态栏与底部悬浮 Dock 会自动与 WorkHub 无缝贴合）
- 可选显卡监控：装有 NVIDIA 显卡驱动（含 `nvidia-smi`）时自动显示 GPU 温度与显存，无独显会自动回退显示 CPU 与内存

### 一键安装与启动
```powershell
git clone --recursive https://github.com/wzhdsb/workhub.git
cd workhub
.\install.bat
```
> 若已克隆但未带 `--recursive`，可运行 `git submodule update --init --recursive` 拉取内置 `TaskMirror` 子模块。

---

## 内置模块与自动化能力

| 空间 | 能力 | 说明 |
| :--- | :--- | :--- |
| **Home** | Telemetry 实时驾驶舱 | CPU / 内存 / GPU 温度与显存（8 秒缓存）、代理/服务状态、TaskMirror 活跃任务、极简实时大时钟 |
| | Quick Launch | 首页醒目常驻快启区，支持点击「✎ 自定义」挑选任意入口、本机软件或 Steam 游戏并持久化 |
| **Infra** | TaskMirror 任务看板 | 作为 Git 子模块内置于 `modules/taskmirror/`，按需一键拉起（`:8801`） |
| **Studio** | 作品、论文与技术项目库 | 支持自由添加与管理本地前端端口、网页或技术项目 |
| **Arcade** | Steam 游戏与娱乐 | 自动扫描本机 Steam `libraryfolders.vdf` 与 `appmanifest_*.acf`（10 分钟缓存 + 手动重扫），加载本地 `librarycache` 封面图并用 `steam://rungameid/` 启动 |
| **System** | 桌面软件与文件箱 | 自动扫描当前电脑用户桌面与公共桌面全部快捷方式及文档，提取真实 Windows 图标并支持分类检索 |

---

## 本机自定义扩展（不泄露隐私）

如果需要接入个人本地服务、静态目录或专属称呼，可复制模板生成本机私有配置 `local_config.json`（已默认被 `.gitignore` 忽略，永不入库）：

```powershell
copy local_config.example.json local_config.json
```

配置字段说明详见 [local_config.example.json](local_config.example.json)。

---

## 常用脚本与快捷键

- **一键切换桌面模式**：
  - 运行 `开启新桌面.bat`（或 `pythonw desktop_switch.py --on`）：一键启动 Seelen UI + WorkHub 桌面层并隐藏原生桌面图标；
  - 运行 `切回原桌面.bat`（或 `pythonw desktop_switch.py --off`）：一键关闭 WorkHub 与 Seelen UI 并恢复原版 Windows 桌面图标；
- 启动托盘与桌面层：运行 `工作台.bat`（支持在首页开启「开机自动后台启动」）
- 停止 WorkHub 主服务：运行 `停止工作台.bat`
- `Ctrl + K`：全量搜索空间、Web 项目、Steam 游戏、桌面软件与文件（`Shift + Enter` 右分屏打开）
