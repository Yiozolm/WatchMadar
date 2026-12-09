# Madar HPC Resource Monitor

一个零依赖的仪表盘，通过 SSH 读取 Madar HPC 的 Slurm GPU 分配、运行任务、调度优先级和文件系统空间。支持 Windows、macOS 和 Linux：核心是一个只用 Python 标准库的本地服务，页面可以在浏览器里看，也可以用桌面版（Tauri）打开。

| 平台 | 网页版（本机服务 + 浏览器） | 桌面版 `apps/desktop`（窗口 + 菜单栏/托盘） | Windows 托盘 .exe |
|---|---|---|---|
| macOS | `python3 server.py --browser` 或双击 `scripts/macos/start-madar.command` | `Madar Monitor.app`，见 [docs/macos.md](docs/macos.md) | — |
| Windows | `python server.py --browser` | Tauri 安装包 | `packaging/windows/build_exe.py` |
| Linux | `python3 server.py --browser` | deb / AppImage | — |

架构、目录规划和后续路线见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 启动（网页版）

需要 Python 3.9 或更高版本，不需要安装任何第三方包。

```bash
python3 server.py            # Windows: python server.py
python3 server.py --browser  # 同时打开浏览器
```

然后访问启动时终端打印的地址（默认 [http://127.0.0.1:8766](http://127.0.0.1:8766)）。服务会从 8766 开始向上探测第一个未被占用的端口，起始端口可用环境变量 `MADAR_DASHBOARD_PORT` 修改。页面默认每 **1 分钟**自动通过 SSH 刷新（可在"采集设置"里改为 15 秒到 5 分钟，或暂停），也可以点击右上角按钮立即刷新。默认使用 `~/.ssh/config` 中名为 `madar` 的主机别名。

`python -m watchmadar`（在 `core/` 目录下）与 `python server.py` 完全等价。常用参数：`--port`、`--host`、`--browser` / `--no-browser`、`--single-instance`（已在运行时只打开页面）、`--settings-file`、`--version`。

## 桌面版（macOS / Windows / Linux）

`apps/desktop` 是 Tauri v2 外壳：原生窗口里显示同一个页面，菜单栏（Windows/Linux 为托盘）图标显示空闲 GPU 数，关闭窗口后继续在后台运行。Python 核心被打包成单文件程序随 app 分发（sidecar），所以用户不需要装 Python。

```bash
python3 -m pip install pyinstaller
python3 packaging/sidecar/build_sidecar.py   # 在目标平台上构建核心
cd apps/desktop && npm install && npm run tauri build
```

macOS 的完整步骤、签名提示和常见问题见 [docs/macos.md](docs/macos.md)，开发说明见 [apps/desktop/README.md](apps/desktop/README.md)。

## 打包为独立 EXE（Windows 托盘版）

零第三方运行时依赖（系统托盘与单实例检测基于 Windows 原生 `ctypes`）：

```powershell
# 安装构建工具（仅打包时需要）
uv pip install --python .\.venv\Scripts\python.exe pyinstaller

# 生成单文件可执行程序 dist\MadarDashboard.exe
.\.venv\Scripts\python.exe packaging\windows\build_exe.py

# 如需最快的冷启动速度，也可构建目录版 dist\MadarDashboard\MadarDashboard.exe
.\.venv\Scripts\python.exe packaging\windows\build_exe.py --onedir

# 发给别人用：目录版并打包成 dist\MadarDashboard-<版本>-win64.zip（解压即用，启动最快）
.\.venv\Scripts\python.exe packaging\windows\build_exe.py --onedir --zip
```

- 版本号取自 `core/watchmadar/__init__.py` 中的 `APP_VERSION`，会写入 exe 的"属性 → 详细信息"。
- 图标由 `web/logo.png` 自动生成多尺寸 `madar.ico`（16–256px，不超过原图尺寸），中间文件放在 `build/windows/`。换成 256×256 的 `logo.png` 后，资源管理器大图标会更清晰。
- 默认增量构建；更换 venv 或依赖后加 `--clean` 重新分析。若提示 exe 被占用，请先从托盘退出正在运行的程序。

运行 `MadarDashboard.exe` 时：

- 无黑框弹窗（后台 `ssh.exe` 调用已禁用控制台窗口），启动后自动打开浏览器并驻留 Windows 系统托盘。
- 支持单实例保护：再次双击会直接打开已运行实例的页面，不会重复启动 SSH 采集。
- 支持命令行参数：`--port`、`--host`、`--no-browser`、`--no-tray`。
- 配置文件 `settings.local.json` 优先保存在 `.exe` 同级目录；若该目录不可写，则自动保存到 `%LOCALAPPDATA%\MadarDashboard\settings.local.json`。

## SSH 配置

可以直接使用已有 SSH 别名：

```bash
python3 server.py
```

如果没有别名，可以显式指定主机、用户名和配置文件：

```bash
# macOS / Linux
MADAR_SSH_HOST=login.madar.ku.ac.ae MADAR_SSH_USER=100069958@ku.ac.ae python3 server.py
```

```powershell
# Windows PowerShell
$env:MADAR_SSH_HOST = "login.madar.ku.ac.ae"
$env:MADAR_SSH_USER = "100069958@ku.ac.ae"
$env:MADAR_SSH_CONFIG = "$env:USERPROFILE\.ssh\config"
python server.py
```

只支持免密（密钥或 ssh-agent）登录：看板以 `BatchMode=yes` 调用本机 OpenSSH，不会弹出密码输入。macOS 上配置密钥的步骤见 [docs/macos.md](docs/macos.md)。

在页面"采集设置"里保存的 SSH 主机、用户名、端口、超时和自动刷新间隔会写入 `settings.local.json`（源码运行时在项目目录下，已加入 `.gitignore`；各平台安装版的位置见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#运行模式与文件位置)），下次启动时自动生效，并且**优先于上面的环境变量**。删除该文件即可恢复为环境变量 / 默认值；文件位置可用 `MADAR_SETTINGS_FILE` 修改。

后端只执行只读命令（全部集中在 `core/watchmadar/remote.py`）：`scontrol show node`、`squeue`、`sprio`、`sshare`、`sacctmgr show assoc`、`sacctmgr show qos`、`df`，以及对家目录各一级子目录执行的 `du`（每个子目录 35 秒超时，后台运行，每 30 分钟最多一次）。GPU 卡片上的占用来自 Slurm 的 GPU 分配信息；登录节点无法读取计算节点的 NVML，所以已用显存、温度和实际利用率显示为 `—`，不会用演示值冒充实时值。显存一栏显示的是该型号的单卡总显存（H200 为 141 GB，取自官方硬件规格）。

存储页还会显示项目共享存储 `/dpc`：你名下各 Slurm 账户对应的项目目录、文档给出的每项目默认配额（2 TB）以及整个文件系统的使用率。单个项目的已用空间不显示——该存储没有普通用户可用的配额命令，`du` 也读不到其他成员的目录。

连接失败时页面显示"未连接"和失败原因，不会回退到演示数据。

服务提供：

- `GET /api/metrics`：当前 JSON 数据（`?force=1` 立即重新采集）
- `GET /health`：健康检查
- `GET /api/settings` / `POST /api/settings`：读取 / 保存采集设置
- `POST /api/test-connection`：用给定（未保存）的 SSH 设置试连一次，返回登录用户、登录节点、耗时或失败原因

## 开发与测试

```bash
python3 -m unittest discover -s tests
```

测试不连真实集群：`tests/fake_cluster` 是一个假的登录节点（假 `ssh` + Slurm/df/du 桩和样例输出），`tests/golden` 是重构前原版 `server.py` 的全部接口输出，新代码必须与之一致。改前端时也可以用它在没有 VPN 的情况下看到完整数据：

```bash
MADAR_SSH_BIN=tests/fake_cluster/ssh MADAR_SSH_CONFIG= python3 server.py --browser
```

目录结构：

```
core/watchmadar/   平台无关的 Python 核心（采集、解析、HTTP、各平台适配）
web/               前端页面（所有外壳共用）
apps/desktop/      Tauri 桌面版
packaging/         PyInstaller 打包：Windows 托盘 exe、桌面版 sidecar
scripts/           各平台一键启动网页版
tests/             假集群、黄金文件、单元测试
docs/              架构与平台说明
```
