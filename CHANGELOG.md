# 更新记录

## 1.3.0 — 接入集群官方配额监控与修复主目录空间统计

- 接入 Madar 集群官方只读配额脚本（`/apps/rc_util/admin_tools/scripts/user_disk_usage.sh`，约每 5 分钟同步一次 OceanStor 配额监控），不再依赖耗时的 `du` 汇总来估算总占用：
  - 主目录（`$HOME`）首包即展示真实的已用空间、硬配额与同步时间；当脚本不可用时自动平滑回退到 `du` 统计。
  - 存储页「项目共享存储 (`/dpc`)」新增逐项目真实配额进度条（如 `kuex0095`、`teach0030`）、已用/上限对比及软配额超限告警标识（`[over soft]`）。
- 修复后台 `du` 扫描因 35 秒超时静默丢弃大目录、导致主目录满盘时仍严重少报的问题：
  - 修复 `(timeout ... &)` 将 `&` 写在子 shell 内导致 `wait` 失效的 bug，改为受控并发（最多 12 并发、单目录 120 秒超时、总超时 160 秒）。
  - 超时未扫完的目录会显式输出 `TIMEOUT` 并在前端明细与饼图（「未完成扫描与其他」）中标注，不再静默丢失。
- 统一 `df`、`du` 与配额展示为二进制 IEC（`1024` 进制），与集群登录配额横幅及 `df -h` / `du -sh` 数值完全对齐。

## 1.2.0 — 新增 Windows 单文件便携版

- 新增 Windows 单文件便携版（`Madar Monitor_1.2.0_x64-portable.exe`）：下载后无需安装、双击即可直接运行，功能与 NSIS 安装版完全一致（原生窗口、系统托盘、单实例保护、关闭窗口后台运行）。
  - 通过 Tauri 桌面端可选 `embedded-sidecar` 特性将 `watchmadar-core.exe` 直接内嵌进单个可执行文件，首次启动解压并校验 SHA-256 后缓存于 `%LOCALAPPDATA%\io.github.yiozolm.watchmadar\sidecar\`，后续启动直接复用缓存并自动清理旧版本。
  - 采集配置（`settings.local.json`）与 WebView2 偏好继续保存在 `%LOCALAPPDATA%`，与 NSIS 安装版共享设置、升级替换不丢配置。
- 新增 Windows 便携版构建脚本 `packaging/windows/build_portable.py`（及 `npm run build:portable`），CI 打 tag 发版时自动同时构建并发布 Windows NSIS 安装包与单文件便携版，并补充 Windows 打包核心的冒烟测试。
- 修复桌面端异常终止/强杀导致 `stdout` 管道同步关闭时，后台 `watchmadar-core --sidecar` 的 `stdin` 监听线程因 `BrokenPipeError` 未执行 `server.shutdown()` 的问题。

## 1.1.3 — 修复 macOS 桌面版后台服务无法启动

- 修复 macOS 桌面版（1.1.0–1.1.2）打开后显示"后台服务启动失败"的问题：安装包用临时签名（ad-hoc）的同时开启了强化运行时（hardened runtime），
  macOS 的库校验因此拒绝加载后台服务（PyInstaller 单文件包）解压出的 Python（`… not valid for use in process … different Team IDs`）。
  现在临时签名构建不再开启强化运行时（`bundle.macOS.hardenedRuntime: false`）；以后改用 Apple 开发者证书签名并公证时再打开。
- CI 打包 macOS 版后会直接启动 `.app` 里签过名的后台服务，等它报告就绪，这类签名问题在发版前就能发现。

## 1.1.2 — 修复界面元素碰撞

- 修复统计卡片（`.stat-card`）底部说明栏采用绝对定位导致英文/窄屏下主数值折行压到底栏的问题（如优先级页 `None Queued` 与底栏重叠），改为纵向 Flex 文档流布局并开启副标签干净换行。
- 为页头、面板头/底栏、优先级公式块、规则卡、账户对比卡及节点/GPU 卡片元信息统一补齐间距与换行防挤压规则，消除窄窗口与中英文切换下的元素碰撞。

## 1.1.1 — 修复 Windows 桌面版 SSH 死锁

- 修复 Windows Tauri 桌面版必现 20 秒 SSH 超时的问题：`watchmadar-core --sidecar` 通过监听 `stdin` 匿名管道感知主进程退出，此前调用 `ssh` 未传入 `stdin=DEVNULL`，导致 Windows 下 `ssh.exe` 继承同一管道并在同步管道锁上死锁。
- 优化 SSH 探测超时的错误展示：不再把完整远程探测命令字符串输出到界面，改为简洁的 `SSH probe timed out after 20s`。
- 修复侧边栏连接状态卡片在出现长错误文本时横向溢出边框及状态圆点被压扁的样式问题。

## 1.1.0 — 跨平台

- 单文件 `server.py` 拆分为平台无关的 `core/watchmadar` 包（远程命令、SSH、解析、采集缓存、HTTP、设置、路径），
  各操作系统差异集中到 `core/watchmadar/platforms/`。`python server.py` 用法不变。
- macOS / Linux：配置与日志改放各平台标准位置（macOS 为 `~/Library/Application Support/MadarDashboard`），
  新增 POSIX 文件锁单实例（`--single-instance`）、SIGTERM 平滑退出、双击启动脚本 `scripts/macos/start-madar.command`。
- 发行打包全面统一至 Tauri v2 桌面版 `apps/desktop`（macOS `.dmg` / Windows NSIS `.exe` / Linux `.deb` & `.AppImage`）：
  原生窗口、菜单栏/托盘实时显示空闲 GPU 数与个人任务、单实例、关闭窗口后台运行；
  Python 核心以 `--sidecar` 模式打包随行（`packaging/sidecar/build_sidecar.py`）。
  移除旧版 Windows 独立 PyInstaller 托盘 `.exe` 打包脚本与手写 Win32 托盘代码，三端桌面版配置统一存放在各自系统用户数据目录（Windows 下为 `%LOCALAPPDATA%\MadarDashboard\`）。
- 前端：修复 Safari / WebKit 在大屏（≥1750×800，UI 放大档位）下页面只占窗口部分高度的问题
  （WebKit 不对 vh 单位应用 CSS zoom，Chromium 会；现在运行时检测）。Chrome / Edge 下显示不变。
- 测试与发布：离线假集群 + 原版接口输出黄金文件 + 单元测试 + Tauri Rust 单测；
  GitHub Actions 在 macOS / Ubuntu / Windows 上运行测试，打 `v*` tag 时自动构建三端 Tauri 安装包并发布 GitHub Release（附 `SHA256SUMS.txt`）。
- 本地服务绑定端口时不再做 127.0.0.1 的反向 DNS 查询（Python `HTTPServer` 默认会做）。这一步在部分 Mac 上会卡约 30 秒，
  让网页版和桌面版启动很慢；GitHub 的 macOS 机器上能稳定复现。
- CI：Python 3.9 只在 macOS 上测（Ubuntu 新镜像已不提供 3.9）；GitHub Actions 升级到 Node 24 版本。
- 去掉未使用的 `_STORAGE_INIT_COMMAND`；HTTP 静态文件只从 `web/` 目录提供（原来源码目录下的其他文件也能被访问到）。

## 1.0.0

- Windows 托盘版首个版本。
