# Madar Monitor 桌面版（Tauri v2）

原生外壳，内容仍是 `web/` 的页面，由 Python 核心 `watchmadar-core` 在本机提供。外壳负责：

- 启动、监控、退出时停止核心（`src-tauri/src/sidecar.rs`，协议见 [docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md#桌面版与核心的约定sidecar-协议)）；
- 菜单栏（macOS）/ 托盘（Windows、Linux）图标：空闲 GPU 数、我的任务、常用操作（`src/status.rs`、`src/lib.rs`）；
- 单实例；关闭窗口后继续在后台运行。

## 准备

| | macOS | Windows | Linux |
|---|---|---|---|
| Rust | [rustup](https://rustup.rs) | rustup（MSVC） | rustup |
| 系统依赖 | Xcode 命令行工具 | WebView2（Win10/11 已自带）、VS Build Tools | `libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev libxdo-dev libssl-dev` |
| Node.js | 18+ | 18+ | 18+ |
| Python | 3.9+，构建 sidecar 时需 `pip install pyinstaller` | 同左 | 同左 |

## 开发

```bash
# 仓库根目录：生成一个直接运行 ./core 源码的 sidecar 启动器（macOS/Linux）
python3 packaging/sidecar/build_sidecar.py --dev

cd apps/desktop
npm install
npm run tauri dev
```

想在没有 VPN 的情况下看到完整数据，启动前设置 `MADAR_SSH_BIN=<仓库>/tests/fake_cluster/ssh MADAR_SSH_CONFIG=`。

## 发布构建

PyInstaller 和 Tauri 都不能跨平台编译，每个平台在自己的机器上（或 CI 对应的 runner 上）构建：

```bash
python3 -m pip install pyinstaller
python3 packaging/sidecar/build_sidecar.py      # → src-tauri/binaries/watchmadar-core-<target>
cd apps/desktop
npm install
npm run tauri build                             # macOS 可加 -- --bundles app,dmg
```

Windows 上也可以在构建完 sidecar 后生成单文件便携版（将 `watchmadar-core.exe` 直接内嵌进桌面端可执行文件，首次启动解压缓存到 `%LOCALAPPDATA%\io.github.yiozolm.watchmadar\sidecar`，后续复用缓存，配置仍与安装版共用 `%LOCALAPPDATA%\MadarDashboard\`）：

```powershell
python packaging/windows/build_portable.py      # → src-tauri/target/release/bundle/portable/*-portable.exe
```

产物在 `src-tauri/target/release/bundle/`。`.github/workflows/ci.yml` 里的 `desktop` 任务会在 macOS（Apple Silicon）、Windows（NSIS 安装包 + 单文件便携版）、Linux 上自动完成同样的步骤并上传安装包。

## 图标

`src-tauri/icons/` 由 `web/logo.png` 生成（`npm run icons`，需要 Pillow）。`tray-template.png` 是 macOS 菜单栏用的黑色模板图，`tray.png` 是 Windows / Linux 托盘用的彩色图。原 logo 只有 66 px，换成更高分辨率的 logo 后重新生成会更清晰。

## 版本号

`core/watchmadar/__init__.py`、`src-tauri/tauri.conf.json`、`src-tauri/Cargo.toml`、`package.json` 四处需要一致，`tests/test_project_layout.py` 会检查。
