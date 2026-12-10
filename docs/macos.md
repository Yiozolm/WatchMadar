# 在 Mac 上使用

两种方式，用的是同一个采集核心和同一个页面：

| | 网页版 | 桌面版（Madar Monitor.app） |
|---|---|---|
| 需要 | Python 3.9+（Xcode 命令行工具自带） | 下载或自行构建的 .app |
| 显示 | 默认浏览器里的标签页 | 独立窗口 + 菜单栏图标（显示空闲 GPU 数） |
| 关闭窗口后 | 关掉终端窗口即停止 | 继续在菜单栏运行，菜单里"退出" |

两者都只在本机 `127.0.0.1` 提供页面，SSH 登录用你自己的密钥。

## 1. 准备 SSH（两种方式都需要）

看板用 `BatchMode=yes` 调用系统自带的 `/usr/bin/ssh`，**只支持免密（密钥）登录**，不会弹出密码框。

```bash
# 1) 生成密钥（已有可跳过）
ssh-keygen -t ed25519 -C "madar"

# 2) 把公钥放到集群上（会要求输入一次集群密码）
ssh-copy-id -i ~/.ssh/id_ed25519.pub 你的用户名@login.madar.ku.ac.ae
```

在 `~/.ssh/config` 里加一个名为 `madar` 的别名（看板默认就用这个名字）：

```
Host madar
    HostName login.madar.ku.ac.ae
    User 你的用户名
    IdentityFile ~/.ssh/id_ed25519
    AddKeysToAgent yes
    UseKeychain yes
```

`UseKeychain yes` 让密钥口令存进钥匙串，从 Finder 启动的桌面版也能直接用。先在终端确认 `ssh madar hostname` 能不输密码地返回登录节点名，再打开看板。如果集群需要校园网或 VPN，看板也一样需要。

## 2. 网页版

```bash
git clone https://github.com/Yiozolm/WatchMadar.git
cd WatchMadar
python3 server.py --browser
```

或者在 Finder 里双击 `scripts/macos/start-madar.command`：它会找一个 3.9 以上的 `python3`，打开浏览器；重复双击只会重新打开页面，不会再启动第二个采集进程。保持那个终端窗口开着，关掉它就停止。

第一次运行 `python3` 时如果弹出"需要安装命令行开发者工具"，点安装即可（或在终端运行 `xcode-select --install`）。用 Homebrew 的 Python 也可以。

设置会保存在仓库目录下的 `settings.local.json`（不会被提交）。

## 3. 桌面版

### 直接下载

前往 [GitHub Releases](https://github.com/Yiozolm/WatchMadar/releases) 下载最新的 Apple Silicon `.dmg`（也可以在 GitHub Actions 页面手动运行 `CI` 后从 Artifacts 获取）。拖进"应用程序"后：

- 这个 app 没有 Apple 开发者签名，第一次打开会被拦下。到"系统设置 → 隐私与安全性"，在页面下方点"仍要打开"；或者在终端执行
  `xattr -dr com.apple.quarantine "/Applications/Madar Monitor.app"`。
- 自己在本机构建的 app 没有这个限制。
- 1.1.0–1.1.2 的 `.dmg` 打开后会显示"后台服务启动失败"，详情里有 `not valid for use in process … Team IDs`：
  这几个版本用临时签名的同时开启了强化运行时（hardened runtime），macOS 因此拒绝加载后台服务自带的 Python。
  请换用 1.1.3 及以后的版本（`tauri.conf.json` 里 `bundle.macOS.hardenedRuntime` 已设为 `false`）。
  以后改用 Apple 开发者证书签名并公证时，再打开强化运行时。

### 自己构建

需要：Xcode 命令行工具、[Rust](https://rustup.rs)、Node.js 18+、Python 3.9+。

```bash
cd WatchMadar
python3 -m pip install pyinstaller                 # 只在构建时需要
python3 packaging/sidecar/build_sidecar.py         # 生成 apps/desktop/src-tauri/binaries/watchmadar-core-aarch64-apple-darwin

cd apps/desktop
npm install
npm run tauri build -- --bundles app,dmg
# 结果：src-tauri/target/release/bundle/macos/Madar Monitor.app
#       src-tauri/target/release/bundle/dmg/Madar Monitor_1.1.0_aarch64.dmg
```

开发时不必每次打包 Python：

```bash
python3 packaging/sidecar/build_sidecar.py --dev   # 生成一个直接运行 ./core 源码的启动器
cd apps/desktop && npm run tauri dev
```

Intel Mac 在本机执行同样的命令即可，产物名里会是 `x86_64-apple-darwin`。

### 使用

- 窗口内容就是网页版的页面，功能完全相同。
- 菜单栏图标旁的数字是当前空闲 GPU 数；鼠标悬停可以看到"我的任务"运行/排队数。断开时显示"—"。
- 点菜单栏图标：打开监控面板 / 在浏览器中打开 / 立即刷新 / 打开配置目录 / 退出。
- 关闭窗口不会退出，点 Dock 图标或菜单栏"打开监控面板"可以再打开。
- 设置保存在 `~/Library/Application Support/MadarDashboard/settings.local.json`。

## 常见问题

| 现象 | 处理 |
|---|---|
| 页面显示"认证失败：密钥未被接受" | 终端里 `ssh madar hostname` 是否需要密码？按第 1 步配置密钥。 |
| "无法解析主机名" / "网络不可达" | 检查 `~/.ssh/config` 里的别名、校园网或 VPN。 |
| 网页版提示需要 Python 3 | `xcode-select --install`，或安装 python.org / Homebrew 的 Python。 |
| 桌面版启动页显示"后台服务启动失败" | 详情里有 `Team IDs`：换用 1.1.3 及以后的版本（见上文"直接下载"）。其他情况多半是构建时漏了 `build_sidecar.py`，按启动页提示重新构建。 |
| 打开 app 提示"已损坏"或"无法验证开发者" | 见上文"直接下载"中的 `xattr` 命令。 |
| 端口 8766 被占用 | 会自动改用 8767 起的下一个空闲端口。 |
| 系统询问是否允许"查找本地网络上的设备" | 选"允许"。集群登录节点在校园内网时，macOS 15 起需要这项权限才能 SSH 过去；之后可在"系统设置 → 隐私与安全性 → 本地网络"里修改。 |
