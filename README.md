# AutoAstrill

**在 macOS 菜单栏检查 Astrill OpenWeb 连接，卡住时从收藏夹里找回可用节点。**

有时 Astrill 仍显示已连接，网页却一直打不开。AutoAstrill 会通过本地代理实际访问两个 HTTPS 站点，再用直连对照判断本地网络是否可用。可以手动点「一键恢复网络」，也可以在熟悉行为后开启后台自动恢复。

[English](docs/README.en.md) · [工作原理](docs/research-and-design.md) · [隐私与安全](SECURITY.md) · [参与开发](CONTRIBUTING.md) · [MIT + NO CLAUDE 1.0](LICENSE)

> 独立社区工具，与 Astrill 官方无隶属关系。需要自行安装 Astrill 并登录。首次启动默认只巡检，**自动切换关闭**。巡检会直接请求 Apple 的网络检测页，并通过 OpenWeb 访问 Google 和 Cloudflare。切换节点可能中断会议、下载和 SSH 连接。

## 使用前确认

| 项目 | 要求 |
| --- | --- |
| 系统 | 构建目标 macOS 13+。主要在 Apple Silicon 上验证，其他系统版本和 Intel Mac 尚未全面测试 |
| Astrill | 已连接 **OpenWeb**，使用英文状态栏菜单。已在 Astrill 3.10.0.3073 验证菜单结构。WireGuard、OpenVPN、StealthVPN 不自动切换 |
| 收藏 | 在 `Favorite servers` 中添加至少两个不同的可用节点。工具只会选择该分组下完整名称唯一、可点击的节点 |
| 编译 | Xcode Command Line Tools，包含 Swift 编译器。首次安装可运行 `xcode-select --install` |
| 命令行 | 可选，需要 Python 3.11+，无需第三方 Python 运行时依赖。只用菜单栏无需 Python |

## 5 分钟上手

### 1. 下载并构建

在 GitHub 点 **Code → Download ZIP** 并解压，或克隆仓库。在终端进入包含 `scripts` 的项目根目录，运行以下命令。如果刚安装开发工具，请先等安装完成。

```bash
swiftc --version
./scripts/build-app.sh
open dist/AutoAstrill.app
```

看到屏幕右上角出现延迟数值、检测状态或离线提示即已启动。应用没有 Dock 图标。它在本机编译并使用 ad-hoc 签名，没有经过 Apple 公证。无需 `sudo`，请勿关闭系统安全保护。

### 2. 给菜单栏 App 授权

1. 点击 AutoAstrill 的菜单栏图标，选择「辅助功能权限」。
2. 打开「系统设置 → 隐私与安全性 → 辅助功能」，启用 **AutoAstrill**。若列表里没有它，点击 `+` 选择刚构建的 App。
3. 确保 Astrill 已连接 OpenWeb。等一次巡检，或从菜单选择「立即执行一次双目标探测」。检查收藏子菜单是否出现你的节点。

通过菜单栏服务操作时，终端和 IDE 无需单独授权。辅助功能权限范围较广，请只运行可信源码构建的应用。重新编译、移动应用或从早期开发版升级后，macOS 可能要求移除旧授权再重新添加。

### 3. 先观察，再决定是否切换

- **只想知道连接好不好**，查看菜单中的两个目标和本地对照。延迟取成功目标中耗时较长的请求，包含 HTTPS 握手。
- **网页打不开**，点击「一键恢复网络」。当前连接正常就结束。仅在本地对照正常且双目标都超时时，才依次尝试候选。恢复就停止。
- **想测试备用节点**，空闲时选择「整理收藏节点」。确认后会实际切换最多 8 个节点。弹窗显示是否能尝试回切。原节点未知时会停在最后测试的节点，可能不可用。
- **想自动恢复**，勾选「自动故障恢复」。连续三轮双目标超时才触发。选择「停止当前操作」可阻止后续点击，已经发出的点击无法撤销。暂停自动切换不会停止巡检或手动操作。

## CLI 速查

下面的命令从项目根目录执行。先确认 `python3 --version` 至少为 3.11。若已经通过 `open` 打开应用，`start` 只会检查服务是否已就绪。

### 查看和预检，不主动切换

```bash
./bin/auto-astrill start
./bin/auto-astrill status
./bin/auto-astrill favorites
./bin/auto-astrill probe --full
./bin/auto-astrill recover --dry-run
./bin/auto-astrill history -n 10
./bin/auto-astrill doctor --redacted
```

从 `favorites` 输出复制一个**完整收藏名**，保留外层英文引号。以下变量仅用于示例，同一个终端会话可重复使用。预检只验证菜单路径，不证明该节点能联网。

```bash
TARGET='替换为完整收藏名'
./bin/auto-astrill switch "$TARGET" --dry-run
```

### 会改变连接的命令

每次按需选择一条。**不要整段执行**。`scan` 会实际轮换节点，无需额外确认。先确认能接受连接中断，并手动核实回切目标。

| 命令 | 作用 |
| --- | --- |
| `./bin/auto-astrill switch "$TARGET"` | 主动选择指定收藏，连接健康时也会切换 |
| `./bin/auto-astrill recover` | 复查当前连接，故障时默认最多尝试 5 个候选 |
| `./bin/auto-astrill recover --max-attempts 2 --budget 40` | 限制尝试次数和发起新点击的秒数 |
| `./bin/auto-astrill scan --limit 3 --return-to "$TARGET"` | 测试排名靠前的 3 个候选，完成后尝试切回指定收藏。省略 `--return-to` 则不回切 |
| `./bin/auto-astrill discover --limit 16` | 主动在收藏和精选地区优先池里寻找可用节点，切到最快节点并记入精选池 |
| `./bin/auto-astrill curate` | 空闲时全量整理所有收藏 + 精选地区池（约 5～8 分钟），重选最优池并锁定最快节点 |
| `./bin/auto-astrill cancel` | 从另一个终端请求停止，取消后不会继续回切。仅按 Ctrl+C 会停止客户端等待 |

### 管理后台服务

| 命令后缀 | 作用 |
| --- | --- |
| `auto on` / `auto off` | 开启或关闭自动恢复，设置跨重启保存 |
| `auto pause 30` / `auto resume` | 暂停 30 分钟或解除暂停。解除暂停不会打开已关闭的自动恢复 |
| `auto clear-quarantine` | 清除隔离和连续切入失败计数，保留历史样本 |
| `schedule on [--hour 3]` / `schedule off` / `schedule status` | 开启、关闭或查看每日凌晨定时全量整理（默认关闭，白天唤醒绝不补跑） |
| `stop` | 退出菜单栏服务，停止巡检，不关闭 Astrill |

例如 `./bin/auto-astrill auto pause 30`。更多参数用 `./bin/auto-astrill --help` 和对应子命令的 `--help` 查看。支持 `--json` 的命令会将进度输出到标准错误。`--dry-run` 只约束本次请求，已有的后台自动恢复仍会按其设置运行。

## 如何理解判断结果

| 现象 | 行为 |
| --- | --- |
| 两个目标均返回 204 | 保持连接。响应慢只提示 |
| 单站失败、证书错误、认证门户、限流、DNS 错误 | 中断连续超时计数，停止自动轮换 |
| 本地对照异常、代理端口不一致、Astrill 已断开 | 暂停切换。先排查 Wi-Fi、门户登录或代理配置 |
| 对照正常且连续三轮双超时（或单目标超时且另一目标 ≥2500ms 连续五轮、或双目标 ≥3500ms 连续六轮） | 自动恢复已开启且不在冷却期时，每波最多尝试 4 个未隔离节点（60 秒预算），失败节点自动隔离 15/30/60 分钟，波次冷却 10 分钟后自动尝试下一批收藏 |
| 切换后双目标正常，但出口相同或无法取得 | 视为网络恢复，不给该节点记成功。`switch_self_healed` 不代表已确认选中指定节点 |

新安装没有历史时按收藏顺序尝试。`T0` 表示近 24 小时有成功记录，`T1` 表示未测或仅有旧记录，`T2` 表示近期仅有失败记录。同档优先考虑切入成功率和恢复耗时。确认失败会隔离 15、30、60 分钟，恢复成功后自动切换冷却 10 分钟。菜单栏通知采用自动淡出的悬浮提示条，不驻留通知中心。

Astrill 的服务器菜单没有可靠的选中标记。工具结合精确点击、路径复查和出口变化推断切入。共享出口、动态出口、同端口手动换点都可能造成误差。需要确定当前连接地区时，请在 Astrill 内复核。

## 常见问题

**启动后没有窗口。** 查看屏幕顶部菜单栏。`./bin/auto-astrill status` 可确认服务是否运行。若提示找不到应用，回到项目根目录重新构建。自定义数据目录过长会超出 macOS Unix 套接字路径限制。

**授权后还是读不到收藏。** 检查授权的是本次构建的 AutoAstrill。确认 Astrill 正在运行，菜单中有 `Favorite servers` 和 `Toggle OFF`。退出并重新打开 AutoAstrill，再执行 `favorites`。应用升级或菜单语言变化可能使控制失效。

**浏览器能上网，为什么显示对照异常？** Apple 检测页可能被拦截或重定向。`probe --full` 可以分别查看对照和代理目标。工具会暂停自动恢复，不会自动更改系统代理、协议或 Kill Switch。

**修改 TOML 为什么没有影响菜单栏？** 菜单栏使用内置策略。示例配置只供 Python 独立探测和决策引擎使用，不能打开或关闭菜单栏自动恢复。详见[配置与开发](CONTRIBUTING.md)。

**如何提交问题？** 先运行 `./bin/auto-astrill doctor --redacted`，检查输出后附在 Issue 中。不要上传完整状态、配置、日志或带收藏名的截图。安全漏洞请看[安全说明](SECURITY.md)。

## 更新和卸载

更新前先退出菜单栏 App。如果勾选了登录启动，移动项目目录前先关闭它。更新源码后重新构建并启动，检查权限和自动恢复开关。旧开发版用户请先在旧版本关闭登录启动，新版应用标识已更换。

卸载时取消「开机自动启动」，退出 AutoAstrill，在系统设置中撤销辅助功能权限，再删除应用和项目目录。需要清除历史时，在 Finder 按 `⌘⇧G` 前往 `~/Library/Application Support/auto-astrill`，核实后删除这一目录。自定义过 `AUTO_ASTRILL_HOME` 时只清理自己指定的专用目录。无需删除 Astrill 的任何文件。

## 许可

本项目使用 [MIT + NO CLAUDE License 1.0](LICENSE)，标识为 `LicenseRef-MITNC-1.0`。它包含对特定主体的限制，属于源码可用许可，不符合 [OSI 开源定义](https://opensource.org/osd)。复制、修改或分发前请阅读完整条款，尤其是第 2 节。许可文本来自[上游冻结版本](https://github.com/the-shop/mitnc/blob/v1.1/versions/MITNC-1.0/LICENSE)。
