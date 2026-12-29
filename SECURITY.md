# 安全与隐私

## 权限和信任边界

- AutoAstrill 通过 macOS 辅助功能操作 Astrill 的状态栏菜单。辅助功能是广泛的系统权限。请先检查源码，再给自己构建的应用授权。无需管理员权限、屏幕录制或 Astrill 密码。
- 控制服务只监听本地 Unix 套接字，权限为 `0600`，校验对端 UID。**同一 macOS 账号下的其他进程也能发起切换、读取状态或停止服务。** 没有额外的应用级鉴权。不要将套接字转发到网络，或放入共享、同步目录。
- 使用专用数据目录。不要让多个实例或其他自动化同时控制 Astrill。直接运行独立辅助工具可能绕开服务的操作互斥和复验。
- 应用不会修改 Astrill 配置文件，也不负责阻断流量。它不能提供 Kill Switch 保护或保证所有应用使用相同网络路径。

## 出站请求

即使自动恢复关闭，启动菜单栏应用也会在明确的 OpenWeb 路径上巡检。若不能接受直接对照请求，请不要启动巡检。退出应用即停止后续巡检。

| 用途 | 默认目标 | 路径 |
| --- | --- | --- |
| 本地连通性与门户检查 | `http://captive.apple.com/hotspot-detect.html` | 绕过 curl 代理，可能暴露本地公网出口。明文 HTTP 结果可能被网络设备改写 |
| HTTPS 连通性 | `https://www.google.com/generate_204`、`https://cp.cloudflare.com/generate_204` | 显式指定本地 OpenWeb 代理 |
| 比较出口 | `https://www.cloudflare.com/cdn-cgi/trace` | 显式指定本地 OpenWeb 代理，在时间允许时请求 |

目标服务可看到请求来源和时间。工具不向项目维护者发送遥测。`doctor` 也会检查直连对照。Python 的 `probe --direct` 和自定义探针会访问指定目标。请使用无需登录的公开 URL，不要在参数或配置里放令牌。

## 本地记录

默认目录是 `~/Library/Application Support/auto-astrill`。`AUTO_ASTRILL_HOME` 可以覆盖它。请勿将该目录放进源码树。

- `state.json` 和 `python-state.json` 包含收藏名、排名样本、时间、隔离状态或故障尝试记录。新版写入权限为 `0600`。7 天是排名窗口，并不保证旧数据自动删除。
- 新版原生事件只写时间和事件类型。Python 日志使用允许字段列表保留结构化诊断。不会主动保存 Cloudflare Trace 的出口地址或响应正文。升级不会重写历史日志，旧记录仍可能含节点名或路径。
- 菜单、系统通知、Shell 历史和普通 CLI 输出可能含节点名、端口、设备路径或网络信息。`--json` 仅改变输出格式。
- 启用登录启动会在 `~/Library/LaunchAgents/org.autoastrill.menubar.plist` 写入应用可执行文件路径。请从菜单关闭该选项后再移动或删除应用。

## 报告问题

公开 Issue 请只附复现步骤、Astrill 版本和经过人工确认的 `./bin/auto-astrill doctor --redacted` 标准输出。不要粘贴原始日志、异常堆栈、用户目录、IP、账号、完整收藏、套接字、系统代理配置或未打码截图。诊断命令失败时请先检查标准错误是否包含本机路径。

安全漏洞请优先使用仓库 **Security → Report a vulnerability**（若已启用）。否则通过仓库维护者公开的私密联系方式沟通，或仅在 Issue 中请求私下联系。不要公开漏洞利用细节或敏感材料。
