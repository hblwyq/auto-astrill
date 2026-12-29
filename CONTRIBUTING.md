# 参与开发

感谢帮助改进 AutoAstrill。提交前请阅读 [LICENSE](LICENSE) 和 [安全说明](SECURITY.md)。只提交有权按本项目许可分发的内容。修改控制逻辑时，请说明哪些命令会改变当前连接、如何取消，以及测试是否使用了真实网络。

## 目录与入口

| 位置 | 职责 |
| --- | --- |
| [app/AutoAstrill](app/AutoAstrill/) | AppKit 菜单、AX 菜单定位、原生探测、恢复引擎、IPC 服务 |
| [auto_astrill](auto_astrill/) | Python CLI、Socket 客户端、独立诊断和模拟引擎 |
| [scripts](scripts/) | 构建脚本、辅助功能菜单工具、原生测试入口 |
| [tests](tests/) | Python 单元测试、Swift 假菜单测试、可选只读实机验证 |
| [设计说明](docs/research-and-design.md) | 故障判定、证据归属、排名和验证边界 |

`start` 通过 macOS 打开编译好的菜单栏 App。`switch`、`recover`、`scan` 和 `auto` 的日常控制逻辑运行在 Swift 服务端。`status` 可回退到本机快照，`favorites` 和 `switch --dry-run` 可回退到独立 AX 工具。`probe`、`check`、`daemon` 和 `simulate` 在 Python 进程内运行。修改一端的判定规则时，同步检查另一端的回归用例。

## 本地检查

在 macOS 上安装 Xcode Command Line Tools 和 Python 3.11+。从项目根目录执行以下命令。离线测试、编译和仿真不需要 Astrill、辅助功能授权或真实切换。

```bash
python3 -B -m unittest discover -s tests -v
./scripts/test-native.sh
./scripts/build-app.sh
./scripts/build-tools.sh
./bin/auto-astrill --version
./bin/auto-astrill simulate
codesign --verify --strict dist/AutoAstrill.app
```

`build-app.sh` 创建菜单栏应用和 CLI 启动器，并将许可证复制进应用资源目录。`build-tools.sh` 只用于独立终端模式，生成 `astrill-menu` 和 `press-favorite`。Python 包本身不含 macOS App 和这两个工具。推荐从源码目录使用生成的启动器。CI 只运行以上离线检查。

### 可选的实机验证

```bash
python3 -B tests/readonly_ipc.py
```

请先构建应用并连接 Astrill OpenWeb。脚本使用临时数据目录和独立的 `--headless` 服务，验证 Socket 权限、第二实例拒绝、读收藏、路径预检、网络探测和退出。脚本会访问外部探测站点，不主动点击节点。没有 AX 权限时只验证拒绝路径。测试进程的授权与通过 Finder 启动的应用可能不同。已有正式服务不会被停止，若其自动恢复已开启，请先自行暂停以排除干扰。

## Python 独立模式

使用 `cp config.example.toml config.toml` 创建本地配置，已有配置请直接编辑。项目根目录的 `config.toml` 会自动加载，也可以显式指定可信文件。不要使用来源不明的配置，配置可指定本机可执行文件和请求目标。

```bash
./bin/auto-astrill -c config.example.toml probe --full
./bin/auto-astrill check --dry-run --no-notify --no-record
./bin/auto-astrill daemon --once --dry-run --no-notify
```

- `[probe]` 设置独立探测目标、超时和复检间隔。自定义目标使用不同的 HTTPS 主机，`generate_204` 路径预期 204，其他路径预期 200。`watched_site_url` 仅供独立引擎诊断。
- `[failover]` 和 `[scoring]` 控制独立引擎。保持 `dry_run = true`。`check --live`、`daemon --live` 或主动关闭干跑会允许真实点击，需要单独授予终端辅助功能权限。不要和菜单栏服务同时运行真实控制。
- `[astrill]` 可指定可信的 App 和辅助工具路径。`[[nodes.candidates]]` 可限制独立引擎的候选，填写完整收藏名。
- `[storage]` 的 `runtime_dir` 设置数据目录。`AUTO_ASTRILL_HOME` 优先级更高。使用覆盖目录时在同一终端通过 `start` 启动并执行后续命令。Finder 启动通常使用默认目录。不要将状态写到 Git 工作区或复用其他服务的目录。

## 提交和发布

1. 对照 `git status --short --ignored` 检查范围。源码提交不得含用户配置、构建目录、日志、凭据、历史节点列表或实验记录。
2. 通过 `git diff --cached --check` 检查空白和冲突标记，审阅暂存的文件名与内容。Git 提交会公开作者和邮箱。希望隐藏邮箱时，先从 GitHub 邮箱设置取得自己的 `noreply` 地址并在仓库内设置。
3. 发布时同步更新 Python 包、`pyproject.toml` 和 App 版本。只从已审阅的提交生成源码包，例如 `git archive --format=zip --prefix=auto-astrill/ -o dist/source.zip HEAD`。不要压缩整个工作目录。
4. 保留完整许可与署名。未完成开发者签名和公证前，建议仅发布源码。不要附带 Astrill 客户端、账号、配置或任何第三方专有资产。
