# Madar HPC Resource Monitor

一个零依赖的仪表盘，通过 SSH 读取 Madar HPC 的 Slurm GPU 分配、运行任务、调度优先级和文件系统空间。支持 Windows、macOS 和 Linux：核心是一个只用 Python 标准库的本地服务，页面可以在浏览器里看，也可以用桌面版（Tauri）打开。

| 平台 | 桌面版 `apps/desktop`（Tauri 安装包，推荐） | 网页版（本机 Python 服务 + 浏览器） |
|---|---|---|
| macOS | `Madar Monitor.app` / `.dmg`（Apple Silicon），见 [docs/macos.md](docs/macos.md) | `python3 server.py --browser` 或双击 `scripts/macos/start-madar.command` |
| Windows | NSIS 安装包（`*-setup.exe`）/ 单文件便携版（`*-portable.exe`） | `python server.py --browser` 或双击 `scripts/windows/start-madar.bat` |
| Linux | `.deb` / `.AppImage` | `python3 server.py --browser` 或运行 `scripts/linux/start-madar.sh` |

架构、目录规划和后续路线见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 桌面版（macOS / Windows / Linux）

`apps/desktop` 是跨平台 Tauri v2 桌面应用：原生窗口显示同一套监控页面，菜单栏 / 系统托盘图标实时展示空闲 GPU 数与个人任务概况，支持单实例保护，关闭窗口后继续在后台运行。Python 核心以 sidecar 形式随包分发，**无需用户本机安装 Python**。

### 直接下载

前往 [GitHub Releases](https://github.com/Yiozolm/WatchMadar/releases) 下载对应平台的安装包：

- **macOS (Apple Silicon)**：`Madar Monitor_*_aarch64.dmg`。未做 Apple 开发者签名，首次打开若提示无法验证，可在“系统设置 → 隐私与安全性”点击“仍要打开”，或在终端运行 `xattr -dr com.apple.quarantine "/Applications/Madar Monitor.app"`。
- **Windows (x64)**：`Madar Monitor_*_x64-setup.exe`（用户级 NSIS 安装包，无需管理员权限）或 `Madar Monitor_*_x64-portable.exe`（单文件便携版，下载双击即用，与安装版共用 `%LOCALAPPDATA%` 下的配置）。未做商业代码签名，若触发 Windows SmartScreen，点击“更多信息 → 仍要运行”即可。
- **Linux (x64)**：`*.deb` 或 `*.AppImage`。

### 自行构建

```bash
python3 -m pip install pyinstaller
python3 packaging/sidecar/build_sidecar.py   # 在目标平台上构建核心 sidecar
cd apps/desktop && npm install && npm run tauri build
# Windows 还可额外构建单文件便携版：
# python packaging/windows/build_portable.py
```

macOS 的完整步骤、签名提示和常见问题见 [docs/macos.md](docs/macos.md)，开发说明见 [apps/desktop/README.md](apps/desktop/README.md)。

## 启动（网页版）

不需要安装包时，也可以直接从源码运行网页版：需要 Python 3.9 或更高版本，零第三方依赖。

```bash
python3 server.py            # Windows: python server.py
python3 server.py --browser  # 同时打开浏览器
```

然后访问启动时终端打印的地址（默认 [http://127.0.0.1:8766](http://127.0.0.1:8766)）。服务会从 8766 开始向上探测第一个未被占用的端口，起始端口可用环境变量 `MADAR_DASHBOARD_PORT` 修改。页面默认每 **1 分钟**自动通过 SSH 刷新（可在"采集设置"里改为 15 秒到 5 分钟，或暂停），也可以点击右上角按钮立即刷新。默认使用 `~/.ssh/config` 中名为 `madar` 的主机别名。

`python -m watchmadar`（在 `core/` 目录下）与 `python server.py` 完全等价。常用参数：`--port`、`--host`（默认只监听 `127.0.0.1`）、`--browser` / `--no-browser`、`--single-instance`（已在运行时只打开页面）、`--settings-file`、`--version`。

## SSH 配置

可以直接使用已有 SSH 别名：

```bash
python3 server.py
```

如果没有别名，可以显式指定主机、用户名和配置文件：

```bash
# macOS / Linux
MADAR_SSH_HOST=login.madar.ku.ac.ae MADAR_SSH_USER=<你的用户名>@ku.ac.ae python3 server.py
```

```powershell
# Windows PowerShell
$env:MADAR_SSH_HOST = "login.madar.ku.ac.ae"
$env:MADAR_SSH_USER = "<你的用户名>@ku.ac.ae"
$env:MADAR_SSH_CONFIG = "$env:USERPROFILE\.ssh\config"
python server.py
```

只支持免密（密钥或 ssh-agent）登录：看板以 `BatchMode=yes` 调用本机 OpenSSH，不会弹出密码输入。macOS 上配置密钥的步骤见 [docs/macos.md](docs/macos.md)。

在页面"采集设置"里保存的 SSH 主机、用户名、端口、超时和自动刷新间隔会写入 `settings.local.json`（源码运行时在项目目录下，已加入 `.gitignore`；各平台安装版的位置见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#运行模式与文件位置)），下次启动时自动生效，并且**优先于上面的环境变量**。删除该文件即可恢复为环境变量 / 默认值；文件位置可用 `MADAR_SETTINGS_FILE` 修改。

后端只执行只读命令（全部集中在 `core/watchmadar/remote.py`）：`scontrol show node`、`squeue`、`sprio`、`sshare`、`sacct`（只查自己的任务）、`sacctmgr show assoc`、`sacctmgr show qos`、`df`、集群配额脚本 `/apps/rc_util/admin_tools/scripts/user_disk_usage.sh`（每 5 分钟同步一次个人主目录与各项目配额），以及对家目录各一级子目录执行的受控并发 `du`（单目录 120 秒超时并记录超时项，后台运行，每 30 分钟最多一次）。GPU 卡片上的占用来自 Slurm 的 GPU 分配信息；登录节点无法读取计算节点的 NVML，所以已用显存、温度和实际利用率显示为 `—`，不会用演示值冒充实时值。显存一栏显示的是该型号的单卡总显存（H200 为 141 GB，取自官方硬件规格）。

存储页同时展示个人主目录配额与项目共享存储 `/dpc`：当集群提供 `user_disk_usage.sh` 时，直接显示主目录及各项目（如 `kuex0095`、`teach0030`）来自 OceanStor 配额监控的真实已用空间、硬配额、软配额超限告警与同步时间，并附上整个 `/dpc` 文件系统的使用率；若集群未部署该脚本，则自动回退到 `du` 统计与默认配额视图。

任务队列页默认显示 GPU 队列（`gpu`、`interactive`），可切换到 CPU 队列或全部。CPU 视图按分区汇总核心、内存和节点状态，不逐个列出节点；哪些是纯 CPU 分区由节点有没有 GPU 自动判断，不写死分区名。总览、空闲 GPU 提醒、排队阶梯和托盘只统计 GPU 分区，不受 CPU 任务影响。

任务提醒（可在"采集设置"里关闭）覆盖自己在 GPU 与 CPU 分区的任务：排队的任务上机，以及任务结束或异常退出时通知，结果以 `sacct` 的记录为准。数组任务只在开始、首次异常、全部结束时各提醒一次；同一次刷新里同类提醒超过 3 条时合并为一条。两次刷新之间就提交并成功跑完的任务不提醒；程序没有运行时结束的任务不会补报。

连接失败时页面显示"未连接"和失败原因，不会回退到演示数据。

服务提供：

- `GET /api/metrics`：当前 JSON 数据（`?force=1` 立即重新采集）
- `GET /api/jobs/history`：近 N 天个人历史作业与资源效率复盘（`sacct` 只读聚合）
- `GET /api/jobs/inspect`：个人单任务详细配置与 `stdout` / `stderr` 日志末尾只读预览
- `GET /api/events` / `POST /api/events/test`：状态迁移通知队列与本机通知测试
- `GET /api/version`：当前版本号与 GitHub Releases 地址
- `GET /health`：健康检查
- `GET /api/settings` / `POST /api/settings`：读取 / 保存采集与通知设置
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
apps/desktop/      Tauri 桌面版（macOS / Windows / Linux 统一发行）
packaging/         PyInstaller 打包：桌面版 sidecar
scripts/           各平台一键启动网页版
tests/             假集群、黄金文件、单元测试
docs/              架构与平台说明
```
