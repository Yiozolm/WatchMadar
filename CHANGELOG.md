# 更新记录

## 1.7.2 — 消耗单位与 FairShare 说明修正

- **同组成员卡片**：「7天消耗 …h」改为「衰减消耗 … 核时」。这个数来自 `sshare` 的 RawUsage，是 CPU 核数 × 运行时长按 7 天半衰期衰减后的累计值，不是最近 7 天的运行小时数；悬停可看说明。数值的算法没有变。
- **优先级规则页**：
  - FairShare 说明由「跑卡越多」改为「占用的 CPU 核时越多」，并注明 GPU 不另外计费。
  - 账户表的列名「近7天衰减负载 (RawUsage)」改为「衰减消耗 (RawUsage)」。
- 英文界面同步修改。

## 1.7.1 — 提交命令、任务通知与 MIG 计数修复

- **提交命令生成器**：
  - `--gres` 改用节点配置里的 GPU 类型名（Madar 上是 `nvidia_h200`）。此前按显卡型号写成 `h200`，生成的 H200 命令会被 Slurm 拒绝。
  - 分区选项改为取自集群：只列出有整卡、且 `AllowAccounts` 包含我的账户的分区；卡数、账户、节点和时限随所选分区变化。`srun` 不再固定提交到只对管理员开放的 `interactive`。
  - 启动命令与任务名按 shell 规则加引号，`$SLURM_JOB_ID` 等变量留到作业里才展开；`srun` 的命令含 `&&`、管道、变量时改由 `bash -c` 执行；带参数的脚本不再被包进 `--wrap`。
  - 查不到可用账户时省略 `--account`，不再填入写死的课题组账户。
- **我的任务通知**：
  - 改为每次刷新用 `sacct` 列出自己最近一天的任务并与上次比较。CPU 分区的任务、数组任务，以及两次刷新之间就失败的任务，现在都能提醒；电脑休眠期间结束的任务唤醒后补报。
  - 只有 `sacct` 给出结果才报告结束，查询失败就等下一次；此前这种情况会误报「✓ 任务已完成」。连续 10 次查不到时提示一次。
  - 数组任务只在开始、首次异常、全部结束时各提醒一次；同一次刷新里同类提醒超过 3 条时合并为一条。
- **MIG 切片不再算作整卡**：GPU 总数、空闲数和节点卡片只计整卡，切片单独标出；使用切片的任务在队列、历史和详情里标为 `MIG`，不计入 GPU·时。`GET /api/metrics` 的节点新增 `mig` 与 `gres_type` 字段。
- **其他修复**：
  - 断连显示离线快照时，任务表不再是空的。
  - 数组任务还没全部跑完时，早已结束的子任务现在能打开详情和日志；此前会误报「仅允许查看当前登录用户本人的作业」。
  - Windows 上 SSH 卡住时，保存设置不再等到超时。
  - 只监听本机时（默认），服务只应答以 IP 地址、`localhost` 或本机名访问的请求，其余返回 403，防止恶意网页借 DNS 重绑定读取数据或修改设置。用 `--host` 开放到局域网时不做此限制。

## 1.7.0 — CPU 队列与 CPU 分区概况

- **任务队列页支持 CPU 队列**：
  - 新增「GPU 队列 / CPU 队列 / 全部」切换（默认仍为 GPU 队列），统计卡片、同组成员卡片与任务表随之切换；跨多节点的长节点列表与长任务名截断显示，悬停查看全文。
  - 新增「CPU 分区概况」面板，按分区汇总已分配 / 空闲 / 不可用核心、内存、节点状态与排队申请核数；维护或离线节点的空闲核不计入可用（与 `sinfo -o %C` 口径一致）。
- **采集与解析**：
  - `squeue` / `sprio` 不再限定 `gpu,interactive` 分区，改为按节点是否带 GPU 自动区分 GPU 与纯 CPU 分区；`GET /api/metrics` 新增独立的 `cpu` 字段，GPU 统计、空闲 GPU 提醒、排队阶梯与托盘仍只计 GPU 分区。
  - CPU 队列按运行 / 排队各最多载入 500 条（我的与同组任务始终保留），总数按全部任务统计。
  - 优先级明细新增 `nice` 扣分项，修复设置了 `--nice` 的任务各项之和与总分对不上的问题。

## 1.6.0 — Windows 持久 SSH 会话复用、本地 SQLite 时序库、潮汐热力图与配额增长预测

- **Windows 持久只读 `ssh -T` 会话复用**：
  - 在 Windows 上自动启用单通道持久 `ssh -T exec /bin/sh` 复用（不继承 sidecar 的 `stdin` 管道、随机 heredoc 与 `BEGIN`/`END:rc` 边界标记、独立 `stdout`/`stderr` 读线程实现精确超时强杀、断连自动重连并可透明回退单次短连接；POSIX 继续沿用 OpenSSH `ControlMaster=auto`）。
  - 慢速后台 `du` 扫描（`timeout=160` / `240`）显式走单次短连接避免阻塞常规轮询；连接参数变更与退出时自动清理持久会话；设置页新增通道复用与回退次数诊断条。
- **轻量 stdlib SQLite 本地时序库 (`watchmadar.db`)**：
  - 取消打包排除 `sqlite3`，按 `(ssh_host, ssh_user, ssh_port)` 隔离存储最新离线快照、`home_du` / `/dpc/...` 扫描缓存、5 分钟分桶集群采样（保留 90 天）及 30 分钟分桶配额采样（保留 180 天）；WAL 模式（状态条统计 `db + wal` 总体积），写入失败时自动降级纯内存模式。
  - 启动时先回填本地持久化 `du` 目录明细（保留重扫触发，不再空白等待）；新增 `GET /api/snapshot` 与 `GET /api/insights` 只读接口，断连有缓存时顶部显示琥珀色离线快照横幅并保留只读页面展示（托盘与通知仍忠实反映离线状态）。
- **Madar 7×24h 忙闲潮汐热力图与空间增长预测**：
  - GPU 节点页新增 7×24h 本地时区潮汐热力图（支持空闲卡数 / 利用率 % / 排队任务切换及近 7 / 30 / 90 天窗口，自动标出最佳蹲卡时段与最忙高峰）。
  - 存储空间页新增 `$HOME`、`/dpc` 项目配额及已扫描个人目录的近 14 天线性拟合日增长率、软硬配额预计满额天数与内联 SVG 趋势线（采样跨度满 1 小时后出估算并标置信度）。

## 1.5.0 — 历史作业死因与效率复盘、在线日志预览、防搁浅参数生成与主动通知

- **个人作业历史复盘与资源效率审计 (`sacct`)**：
  - 任务队列页新增「近期历史与效率复盘」视图及 `GET /api/jobs/history` 只读接口（支持近 3 / 7 / 14 / 30 天窗口与 60 秒缓存），自动聚合作业主记录与 `.batch` / step 子步的峰值内存 `MaxRSS` 与 `TotalCPU`（多节点任务自动按单节点内存配额校准对比）。
  - 自动识别并高亮 `OUT_OF_MEMORY`（OOM）、`TIMEOUT`（墙钟超时）、`NODE_FAIL`、非零退出码以及完成作业的内存 / CPU 申请冗余（`seff` 风格效率条），汇总累计消耗与异常损耗的 `GPU·h`。
- **个人任务详情抽屉与在线日志尾部预览**：
  - 新增 `GET /api/jobs/inspect` 只读单次 SSH 探测接口，严格校验作业归属（仅限当前登录用户本人作业），融合 `scontrol show job` 与 `sacct` 元数据并支持 `%j` / `%A` / `%a` / `%u` / `%x` 路径占位符解析。
  - 点击实时队列或历史列表中的个人任务即可滑出详情抽屉，在线查看 `StdOut` / `StdErr` 日志末尾（自动剥离 ANSI 控制符并折叠 `\r` 渲染 `tqdm` 进度条，运行中任务支持 10 秒自动追更）。
- **防搁浅 `sbatch` / `srun` 提交命令生成器**：
  - 任务队列页新增「防搁浅提交命令生成」视图，并支持从 GPU 节点卡片（「⚡ 配参」）与优先级推演器一键带入预设跳转。
  - 自动结合各在线节点的实时空闲 GPU、剩余 CPU 核数与可用物理内存，以及个人可用最高 FairShare 账户与 QoS 档位，自动收敛参数绕过 CPU/内存搁浅并生成 `#SBATCH` 脚本头、`sbatch` 单行命令或 `srun --pty` 交互终端命令。
- **本机系统通知、开机静默自启与新版本检测**：
  - 新增状态迁移通知引擎（`GET /api/events`、`POST /api/events/test`）：支持个人任务上机运行、结束（自动通过针对性 `sacct` 附带 OOM/超时等真实死因）、非搁浅可用空卡达到自定义蹲卡阈值（≥1/2/4/8 卡，带冷却防抖）以及 `$HOME` / `/dpc` 配额达 90% 或超软配额告警；Tauri 桌面版后台驻留托盘时使用原生系统通知，纯网页版自动回退至浏览器 Web Notification（通过 `X-Desktop-Shell` 协同避免重复弹窗）。
  - Tauri 桌面版托盘菜单新增「开机静默自启 (Launch at Login)」勾选开关（以 `--minimized` 启动直接静默驻留系统托盘/菜单栏）与版本更新入口；顶栏与设置页新增非侵入式 GitHub Releases 新版本检测提示。

## 1.4.2 — 任务队列新增 CPU 核数展示

- **任务队列 CPU 核数透视**：
  - `squeue` 探测命令追加 `%C` 字段并在 `parse_jobs` 中解析作业的 CPU 总核数 `cpus`（数组任务按单子任务核数显示，兼容旧格式缺失字段时回退为 `0`）。
  - 任务队列页表格在 `GPU` 列后新增 `CPU` 列（支持数组任务 `核数×子任务数` 与中英文悬停提示，缺少字段时显示 `—`），同时在「运行中 (RUNNING)」汇总卡片底部展示运行中任务的 GPU / CPU 占用总计。

## 1.4.1 — 项目共享存储支持自定义个人目录按需扫描

- **项目共享存储 (`/dpc`) 个人目录容量扫描**：
  - 存储空间页的「项目共享存储」模块新增 **添加扫描目录** 栏，支持按项目前缀快速添加或粘贴完整 `/dpc/<项目>/<子目录>` 路径（同一项目可添加多个自定义目录名，如 `100069958`、`100069958_ku`），列表自动持久化至 `settings.local.json` 并支持随时移除。
  - 新增 `POST /api/storage/project-dirs` 与 `POST /api/storage/scan-project` 接口，按需手动点击才执行只读 `du -sk -x` 扫描（并发上限 6、单条目 120 秒超时、多目录串行队列，避免对 `/dpc` 元数据服务造成自动轮询压力）。
  - 扫描完成后在对应项目卡片内展示个人目录占用、占项目总已用与配额比例、超时/缺失/权限告警以及可折叠的 Top 10 子目录明细。

## 1.4.0 — 调度与资源透视增强、采集提速与桌面托盘状态升级

- **节点内存与作业剩余时限透视**：
  - 解析运行中作业的剩余墙钟时限（`MM:SS` / `HH:MM:SS` / `D-HH:MM:SS`），在单卡与任务队列展示剩余时长，并在全集群 0 空闲卡满载时提示「最早预计释放时间」。
  - 节点卡片新增物理内存分配展示（`RealMemory` / `AllocMem`），并支持识别因内存耗尽而无法调度的搁浅空闲 GPU（与现有 CPU 搁浅检测互补）。
  - 打通「任务队列节点名 → 节点单卡视图」与「忙碌单卡 → 任务队列」双向点击跳转，首页利用率迷你折线图改为后端最近 24 次真实采样趋势，顶部集群徽章升级为实时 SSH 探测延迟与快捷跳转入口。
- **Slurm 解析与短周期刷新修复**：
  - 修复设置 15 秒 / 30 秒自动刷新时后端仍受固定 50 秒缓存 TTL 限制的问题，缓存有效期现随轮询档位动态缩放。
  - 修复 `squeue` 带节点后缀的等待原因（如 `ReqNodeNotAvail, UnavailableNodes:...`）以及 `PartitionTimeLimit`、`QOSGrp*`/`AssocGrp*` 等阻塞状态被误判为 `eligible` 的问题。
  - 补齐跨多节点作业（如 `gpu-[01-02]`）的总卡数计算与单节点展开归属、折叠排队任务数组（`_[2-6%k]`）的实际子任务统计，并排除 0-GPU 交互式作业占用单卡槽位。
- **采集性能与桌面端体验优化**：
  - 将 `sacctmgr show assoc` 移入 10 分钟静态缓存，减少常规轮询对 `slurmdbd` 的查询压力；macOS / Linux 自动启用 OpenSSH `ControlMaster` 连接复用。
  - Tauri 托盘通过 `X-Refresh-Ms` 响应头合并本地轮询请求；Windows / Linux 托盘图标新增动态状态圆点（有空卡绿 / 满载或受限橙 / 断连红）及悬停最早释放倒计时提示。
  - 补齐 `.toast.error` 报错提示配色、深浅色主题 `localStorage` 持久化、手动刷新按钮旋转加载态，以及矮屏与分屏窗口下的自适应滚动防裁切。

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
