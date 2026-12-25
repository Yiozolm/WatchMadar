# 假登录节点（离线测试用）

`ssh` 是一个替身：接收与 OpenSSH 相同的参数，把远程命令交给本机 `bash` 执行；`bin/` 里的
`scontrol`、`squeue`、`sprio`、`sshare`、`sacctmgr`、`df`、`du` 等桩程序打印 `data/` 里的样例输出。
不会连接任何真实集群。

```bash
# 在没有 VPN 的情况下看到完整页面（开发前端时很方便）
MADAR_SSH_BIN=tests/fake_cluster/ssh MADAR_SSH_CONFIG= python3 server.py --browser
```

样例集群：9 个 GPU 节点 × 8 张 H200，覆盖运行/空闲/维护(DRAIN)/离线(DOWN)/预留/受限分区/已预排期、
CPU 不足导致的"缺 CPU"空闲卡、4 个纯 CPU 节点（`cpu` 分区，任务在 `squeue_cpu.txt` / `sprio_cpu.txt`）、数组任务、不在 sprio 里的新任务、提交上限为 0 的账户、QoS、项目存储 `/dpc`。
当前用户是 `100012345`（课题组账户 `kuex0095`）。

模拟连接失败的主机名：`fail-auth`、`fail-dns`、`fail-refused`、`fail-timeout`、`fail-hostkey`、
`fail-unreachable`、`fail-hang`（永不应答）。

环境变量：`MADAR_FAKE_ROOT`（假 `$HOME` 与 `/dpc` 的位置，默认 `/tmp/madar-fake-cluster`）、
`MADAR_FAKE_SSH_DELAY`（应答前等待秒数）、`MADAR_FAKE_SSH_LOG`（每次调用写一行 JSON）。
需要 bash，Windows 上不可用。
