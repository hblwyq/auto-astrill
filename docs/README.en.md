# AutoAstrill for macOS

[中文说明](../README.md) · [Security and privacy](../SECURITY.md) · [Contributing](../CONTRIBUTING.md)

Astrill OpenWeb can look connected while HTTPS requests stall. AutoAstrill checks two independent endpoints and can try your favorite servers until connectivity returns. This independent community tool requires your own Astrill installation and subscription. It is unaffiliated with Astrill.

**Automatic switching starts disabled.** Monitoring starts when the menu bar app launches. It checks Apple's captive portal page over direct HTTP, bypassing the curl proxy. It checks Google and Cloudflare over OpenWeb and may query Cloudflare Trace to compare exit addresses in memory. Quit the app to stop monitoring. Switching may interrupt calls, downloads and SSH sessions.

## Quick start

1. Use macOS 13 or newer with Xcode Command Line Tools. Run `xcode-select --install` if needed. The main test environment is Apple Silicon. The app UI is in Chinese.
2. Connect Astrill in **OpenWeb** mode and add at least two servers to `Favorite servers`. The app expects the English Astrill menu tested with version 3.10.0.3073. It does not switch WireGuard or OpenVPN tunnels.
3. Download and extract the repository, then run these commands from its root.

```bash
./scripts/build-app.sh
open dist/AutoAstrill.app
```

4. Look in the macOS menu bar. There is no Dock window. Click `辅助功能权限` and enable AutoAstrill in System Settings → Privacy & Security → Accessibility. Rebuilding or moving the ad-hoc signed app may require granting permission again. Do not disable macOS security protections.
5. Choose `立即执行一次双目标探测` to check connectivity. `一键恢复网络` tries favorites only if both probes time out and the direct control succeeds. `停止当前操作` prevents further clicks, including a return trip. `自动故障恢复` opts into unattended switching.

## Optional CLI

Python 3.11+ is required for the CLI only. No third-party Python runtime dependencies are needed. With the app running, the CLI sends control requests through a local user-only Unix socket. Other processes running as your user can also control the service.

```bash
./bin/auto-astrill status
./bin/auto-astrill favorites
./bin/auto-astrill probe --full
./bin/auto-astrill recover --dry-run
./bin/auto-astrill doctor --redacted
```

Replace the example name with an exact favorite. This command previews the menu path without clicking it.

```bash
./bin/auto-astrill switch 'Exact favorite name' --dry-run
```

Removing `--dry-run` permits a real switch. `recover` first checks the current connection and tries up to five favorites by default. `scan --limit 3 --return-to 'Exact favorite name'` actually changes servers and attempts to return to the specified favorite. Omitting `--return-to` leaves the last selection active. Send `cancel` from another terminal to stop a task. Ctrl+C only stops the waiting client.

`auto on` enables unattended recovery after three consecutive rounds of dual timeouts with a healthy control. Automatic recovery allows up to three clicks within 60 seconds, then waits for a healthy round. Recovery starts a five-minute cooldown. `auto pause 30`, `auto resume`, `auto off` and `stop` are available. Prefix each command with `./bin/auto-astrill`.

The Astrill menu lacks reliable selection readback. A changed exit after a precise click provides evidence, not a guarantee of server identity. If connectivity returns without a confirmed change, recovery stops without crediting the candidate. Verify geographic location in Astrill when it matters.

## Privacy, updates and removal

Only share reviewed output from `doctor --redacted`. Local state contains favorite names. Never post raw logs, configuration, screenshots or unredacted JSON. The native app uses built-in policies. The TOML example configures the separate Python engine.

Before updating or removing, disable `开机自动启动` if enabled and quit the app. To update, rebuild and reopen it. To uninstall, revoke Accessibility permission and remove the app and source directory. To erase local history, review and remove `~/Library/Application Support/auto-astrill` or your dedicated custom data directory.

## License

[MIT + NO CLAUDE 1.0](../LICENSE), `LicenseRef-MITNC-1.0`. This source-available license excludes specific parties and does not meet the [OSI Open Source Definition](https://opensource.org/osd). Read the full terms before redistribution.
