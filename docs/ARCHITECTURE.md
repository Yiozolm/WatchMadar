# 架构与目录规划

目标：一套采集逻辑、一套前端，在 Windows / macOS / Linux 上都能用，并为以后的手机端留好接口。

## 分层

```
┌────────────────────────────── 外壳（按平台选择）──────────────────────────────┐
│     浏览器（源码运行，任意平台）     │  Tauri 桌面版 apps/desktop（全平台统一） │
└──────────────────┬───────────────────┴───────────────────┬─────────────────────┘
                   │ http://127.0.0.1:8766                 │ 窗口加载同一地址 + sidecar
┌──────────────────▼───────────────────────────────────────▼─────────────────────┐
│ web/           前端：index.html · app.js · styles.css（所有外壳共用）           │
├─────────────────────────────────────────────────────────────────────────────────┤
│ core/watchmadar   Python 3.9+，只用标准库                                       │
│   http_server   静态文件 + JSON API          cli        运行模式与参数          │
│   collector     缓存 / single-flight / 后台刷新                                 │
│   slurm,storage 纯解析函数（命令输出 → JSON）                                    │
│   remote, ssh   在登录节点执行的只读命令，经本机 OpenSSH 发送                    │
│   settings,paths 配置与文件位置               platforms  操作系统差异           │
└─────────────────────────────────────────────────────────────────────────────────┘
            │ ssh（BatchMode，只支持密钥 / agent 登录）
            ▼
        Madar 登录节点：scontrol · squeue · sprio · sshare · sacct · sacctmgr · df · du
```

规则：平台相关的代码只能出现在两个地方——`core/watchmadar/platforms/`（Python 侧）和 `apps/`（原生外壳）。采集、解析、HTTP、前端都不允许出现 `if 系统 == ...`。少数几处保留在原位的系统判断（`ssh.exe` 路径、`CREATE_NO_WINDOW`、Windows 端口独占）只影响 Windows 本身的行为。

## 目录

```
WatchMadar/
├── server.py                    兼容入口：python server.py ＝ python -m watchmadar
├── core/watchmadar/             平台无关的核心包
│   ├── remote.py                登录节点上执行的全部 shell 命令（只读），一次刷新一次 SSH
│   ├── ssh.py                   找 ssh、拼参数、执行、连接测试与错误分类
│   ├── slurm.py                 Slurm 输出解析（纯函数，可单测）
│   ├── job_events.py            比较两次 sacct 列表，得出任务上机 / 结束提醒（纯函数）
│   ├── storage.py               df / du 解析（纯函数）
│   ├── collector.py             缓存、single-flight、stale-while-revalidate、du 后台扫描
│   ├── settings.py              采集设置：环境变量默认值 + settings.local.json
│   ├── paths.py                 资源、配置、日志的位置（源码 / 冻结版 / 各平台）
│   ├── http_server.py           静态页面 + /api/*，只绑定 127.0.0.1，校验 Host 请求头
│   ├── cli.py                   入口：浏览器模式 / --sidecar
│   └── platforms/               base · macos · linux · windows · win32（单实例锁）
├── web/                         前端静态文件
├── apps/desktop/                Tauri v2 桌面版
│   ├── ui/index.html            启动页（等待后台服务，失败时显示原因）
│   ├── scripts/make_icons.py    由 web/logo.png 生成图标
│   └── src-tauri/               Rust：窗口、菜单栏/托盘、单实例、sidecar 管理
│       ├── src/lib.rs           应用骨架、托盘菜单
│       ├── src/sidecar.rs       启动 / 监控 / 停止 Python 核心
│       ├── src/status.rs        菜单栏标题：空闲 GPU、我的任务、后台事件轮询
│       ├── src/autostart.rs     开机静默自启（Windows 注册表 / macOS LaunchAgent / Linux XDG）
│       ├── src/notify.rs        跨平台原生系统通知
│       └── binaries/            各平台构建出的 watchmadar-core-<target>（不入库）
├── packaging/
│   ├── common.py                PyInstaller 公共配置（资源、排除模块、版本号）
│   ├── entrypoint.py            冻结版入口
│   ├── sidecar/build_sidecar.py 桌面版后台服务（单文件，或 --dev 源码启动器）
│   └── windows/build_portable.py Windows 单文件便携版（内嵌 sidecar）
├── scripts/                     一键启动网页版：macos/ · linux/ · windows/
├── tests/
│   ├── fake_cluster/            假登录节点：假 ssh + Slurm/df/du 桩 + 样例输出
│   ├── golden/                  原版 v1.0.0 记录的 API 输出（回归基准）
│   ├── support/api_capture.py   启动服务、调用所有接口、规范化输出
│   ├── web/                     前端测试（Node，由 test_web.py 调用，没装 Node 时跳过）
│   └── test_*.py                回归、解析、通知、运行时、版本一致性
├── docs/                        本文件、macOS 说明
└── .github/workflows/           CI：测试 + 各平台打包
```

以后新增平台的位置：

| 计划 | 放在哪里 | 依赖 |
|---|---|---|
| Linux 托盘、安装包 | 已由 `apps/desktop` 覆盖（deb / rpm / AppImage） | 无 |
| 开机自启、任务通知、自动更新 | `apps/desktop/src-tauri`（tauri-plugin-autostart / notification / updater） | 无 |
| 手机（iOS / Android） | `apps/desktop` 加 Tauri mobile 目标，或单独 `apps/mobile/` | 手机上不能调用 `ssh` 程序，需要 Rust 版采集层（见下文） |
| 其他 Slurm 集群 | `core/watchmadar/` 增加集群配置（分区名、配额、GPU 显存表） | 无 |

## 运行模式与文件位置

| 模式 | 启动方式 | 设置文件 `settings.local.json` |
|---|---|---|
| 源码 / 网页版 | `python3 server.py`，或 `scripts/` 里的启动脚本 | 仓库根目录（已 git-ignore，与原版一致） |
| Windows 桌面版 | `Madar Monitor`（NSIS 安装包 / 单文件便携版 `*-portable.exe`） | `%LOCALAPPDATA%\MadarDashboard\`（便携版内置核心首次启动缓存于 `%LOCALAPPDATA%\io.github.yiozolm.watchmadar\sidecar\`） |
| macOS 桌面版 | `Madar Monitor.app` | `~/Library/Application Support/MadarDashboard/` |
| Linux 桌面版 | `.deb` / `.AppImage` | `~/.config/madar-dashboard/` |

环境变量 `MADAR_SETTINGS_FILE` 或参数 `--settings-file` 可以覆盖以上位置。所有平台的桌面版冻结 sidecar 都只往各平台标准用户数据目录写配置，不往安装目录或 app 包里写文件（避免破坏签名或升级/卸载时丢失配置）。

## 桌面版与核心的约定（sidecar 协议）

`apps/desktop` 以 `watchmadar-core --sidecar --port 8766` 启动核心：

1. 核心开始监听后，在 stdout 打印一行
   `WATCHMADAR_READY {"url": ..., "port": ..., "pid": ..., "version": ..., "settings_file": ..., "data_dir": ...}`；
   桌面版读到后把窗口导航到该地址。
2. 核心发现 stdin 被关闭（父进程退出，包括崩溃）就自行停止，不会留下孤儿进程和占用的端口。
3. 端口固定从 8766 起找，页面的 origin 保持不变，语言等页面偏好（localStorage）才不会丢。
4. 仪表盘页面来自 `http://127.0.0.1`，属于远程来源，拿不到任何 Tauri API；只有本地启动页有最小权限。

桌面版的菜单栏数字由 `status.rs` 定时读取 `/api/metrics`（间隔跟随页面里的"自动刷新间隔"，设为暂停时不轮询），所以窗口关掉后数字也是新的。

## 为什么是"网页核心 + Tauri"，不是 Electron

| | 网页版（本机服务 + 浏览器） | Tauri | Electron |
|---|---|---|---|
| 体积 | 无需打包（有 Python 即可）；冻结后约 12 MB | 壳约 6 MB + 核心约 12 MB（Linux release 实测） | 100 MB 以上 |
| 常驻内存 | 浏览器标签页 | 系统 WebView，较低 | 自带 Chromium，较高 |
| 托盘 / 菜单栏、单实例、自启 | 各平台单独写（现有 Win32 实现） | 官方插件，一套代码 | 内置 |
| 复用现有代码 | 100% | 前端与 Python 核心 100%（sidecar） | 需要再打包 Python，或把解析层重写为 JS |
| 手机 | 只能访问电脑上的服务 | v2 支持 iOS / Android（需 Rust 采集层） | 不支持 |

浏览器本身不能发起 SSH，所以"纯网页"一定需要一个后端。把后端放到公共服务器上，又要替每个人保管 SSH 密钥，因此后端始终跑在用户自己的电脑上。网页版作为所有平台的底座保留，Tauri 只是在它外面加一层原生壳。

## 测试策略

- `tests/fake_cluster/ssh` 模拟登录节点：接收与 OpenSSH 相同的参数，在本机用 bash 执行远程命令，其中的 Slurm / df / du 命令换成返回样例数据的桩。特殊主机名（`fail-auth`、`fail-dns`、`fail-hang`……）模拟各类连接失败。开发前端时也可以用它在没有 VPN 的情况下看到完整数据：
  `MADAR_SSH_BIN=tests/fake_cluster/ssh python3 server.py --browser`
- `tests/golden/` 是拆分前的原版 `server.py`（v1.0.0）在假集群上的全部接口输出。拆分后的代码在 Python 3.9 / 3.13 和 PyInstaller 冻结版上都与之逐字节一致；之后唯一变化的是三个前端文件的哈希（WebKit 缩放修正，见 CHANGELOG）。
- 以后若把采集层移植到 Rust（为手机端），用同一套假集群数据和黄金文件验证即可。
- 运行：`python3 -m unittest discover -s tests`（不需要任何第三方包；Windows 上会跳过依赖 bash 的用例）。
