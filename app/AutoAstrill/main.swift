import Cocoa
import ApplicationServices

final class AutoAstrillMenuAppDelegate: NSObject, NSApplicationDelegate {
    private let engine = CoreEngine()
    private let toast = ToastNotifier()
    private var server: ControlServer?
    private var statusItem: NSStatusItem!
    private let headless: Bool

    init(headless: Bool) {
        self.headless = headless
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        if !headless {
            statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
            statusItem.button?.title = "🟡 Astrill"
            rebuildMenu()
            engine.setUpdateHandler { [weak self] in
                self?.updateTitleAndMenu()
            }
            engine.setNotifyHandler { [weak self] title, subtitle, body in
                self?.toast.show(title: title, subtitle: subtitle, body: body)
            }
        }

        do {
            let srv = ControlServer(engine: engine)
            try srv.start()
            self.server = srv
        } catch {
            fputs("ControlServer failed to start: \(error.localizedDescription)\n", stderr)
            exit(EXIT_FAILURE)
        }

        engine.startBackgroundMonitoring()
        updateTitleAndMenu()
    }

    func applicationWillTerminate(_ notification: Notification) {
        engine.cancelCurrentTask()
        engine.stopBackgroundMonitoring()
        server?.stop()
    }

    private func updateTitleAndMenu() {
        guard !headless, let btn = statusItem.button else { return }
        let snap = engine.statusSnapshot()
        if let task = snap.busy_task {
            btn.title = "🔄 \(task.prefix(14))"
        } else if snap.mode != "openweb" {
            btn.title = snap.mode == "disconnected" ? "⚪ 未连接" : "⚪ 离线"
        } else if snap.paused_remaining_sec > 0 {
            btn.title = "⏸ 暂停"
        } else if let r = snap.last_round, r.all_targets_ok {
            let ms = Int(r.primaryRttMs ?? 0)
            btn.title = snap.auto_enabled ? "🟢 \(ms)ms · 自动" : "🟢 \(ms)ms"
        } else if snap.consecutive_round_failures > 0 {
            btn.title = "🔴 \(snap.consecutive_round_failures)/3"
        } else {
            btn.title = "🟡 检测中"
        }
        rebuildMenu(snap: snap)
    }

    private func rebuildMenu(snap: StatusSnapshot? = nil) {
        guard !headless else { return }
        let st = snap ?? engine.statusSnapshot()
        let menu = NSMenu()
        menu.autoenablesItems = false

        // Status summary header
        let modeLine = NSMenuItem(title: "状态：\(st.last_status_line)", action: nil, keyEquivalent: "")
        modeLine.isEnabled = false
        menu.addItem(modeLine)

        let nodeLabel = st.last_known_favorite ?? "未确认（当前 Astrill 版本无读回标记）"
        let nodeItem = NSMenuItem(title: "最近节点：\(nodeLabel)", action: nil, keyEquivalent: "")
        nodeItem.isEnabled = false
        menu.addItem(nodeItem)

        let pathItem = NSMenuItem(
            title: "路径：\(st.mode)  端口：\(st.proxy_port.map(String.init) ?? "无")  收藏：\(st.favorites_count) 个  精选：\(st.curated_count) 个",
            action: nil, keyEquivalent: ""
        )
        pathItem.isEnabled = false
        menu.addItem(pathItem)

        if let r = st.last_round, !r.targets.isEmpty {
            let tSummary = r.targets.map { "\($0.alias):\($0.ok ? "\(Int($0.total_ms))ms" : $0.error_kind)" }.joined(separator: " | ")
            let tItem = NSMenuItem(title: "双目标：\(tSummary)（对照:\(r.local_control)）", action: nil, keyEquivalent: "")
            tItem.isEnabled = false
            menu.addItem(tItem)
        }

        if !st.last_nightly_summary.isEmpty {
            let nightlyLine = NSMenuItem(title: "上次整理：\(st.last_nightly_summary)", action: nil, keyEquivalent: "")
            nightlyLine.isEnabled = false
            menu.addItem(nightlyLine)
        }

        menu.addItem(.separator())

        // Primary actions
        let recItem = NSMenuItem(title: "⚡ 一键恢复网络", action: #selector(onRecoverNow), keyEquivalent: "r")
        recItem.target = self
        recItem.isEnabled = (st.busy_task == nil)
        menu.addItem(recItem)

        let discoverItem = NSMenuItem(title: "🔍 重新寻找可用节点（含地区）...", action: #selector(onDiscoverNodes), keyEquivalent: "d")
        discoverItem.target = self
        discoverItem.isEnabled = (st.busy_task == nil)
        menu.addItem(discoverItem)

        let cancelItem = NSMenuItem(title: "⏹ 停止当前操作", action: #selector(onCancelTask), keyEquivalent: ".")
        cancelItem.target = self
        cancelItem.isEnabled = (st.busy_task != nil)
        menu.addItem(cancelItem)

        // Dynamic Favorites + Curated submenu sorted by V2 Recovery-First ranking
        let favTotal = st.favorites_count + (st.curated_count > 0 ? st.curated_count : 0)
        let favMenuItem = NSMenuItem(title: "⭐ 切换收藏与精选节点（收藏 \(st.favorites_count) 个）", action: nil, keyEquivalent: "")
        _ = favTotal
        let favSub = NSMenu()
        let rows = engine.rankedFavorites(includeQuarantined: true)
        if rows.isEmpty {
            let empty = NSMenuItem(title: st.ax_trusted ? "未读取到收藏节点" : "需先给 AutoAstrill.app 授权辅助功能", action: nil, keyEquivalent: "")
            empty.isEnabled = false
            favSub.addItem(empty)
        } else {
            for row in rows {
                let qTag = row.quarantined_remaining_sec > 0 ? " [隔离 \(Int(row.quarantined_remaining_sec / 60))m]" : ""
                let badge = (row.group != nil && row.group != "Favorite servers") ? "[精选·\(row.group!)] " : "[T\(row.tier)] "
                let rateStr = row.recovery_attempts > 0 ? " · 切入\(row.recovery_successes)/\(row.recovery_attempts)" : " · 未测速"
                let medStr = row.median_recovery_ms.map { " · \(String(format: "%.1f", $0 / 1000.0))s" } ?? ""
                let item = NSMenuItem(
                    title: "\(badge)\(row.name)\(rateStr)\(medStr)\(qTag)",
                    action: #selector(onSwitchFavorite(_:)),
                    keyEquivalent: ""
                )
                item.target = self
                item.representedObject = row.name
                item.isEnabled = (st.busy_task == nil)
                favSub.addItem(item)
            }
        }
        favMenuItem.submenu = favSub
        menu.addItem(favMenuItem)

        let scanItem = NSMenuItem(title: "📊 整理前 8 个收藏节点...", action: #selector(onScanFavorites), keyEquivalent: "")
        scanItem.target = self
        scanItem.isEnabled = (st.busy_task == nil)
        menu.addItem(scanItem)

        let curateItem = NSMenuItem(title: "🏆 全量整理并重选最优节点（约 5～8 分钟）...", action: #selector(onCurateNow), keyEquivalent: "")
        curateItem.target = self
        curateItem.isEnabled = (st.busy_task == nil)
        menu.addItem(curateItem)

        menu.addItem(.separator())

        // Auto-failover & nightly schedule controls
        let autoItem = NSMenuItem(title: "🔄 自动故障恢复（收藏 → 精选地区 → 自动清隔离重轮）", action: #selector(onToggleAuto), keyEquivalent: "")
        autoItem.target = self
        autoItem.state = st.auto_enabled ? .on : .off
        menu.addItem(autoItem)

        let hh = String(format: "%02d:00", st.nightly_scan_hour)
        let nightlyItem = NSMenuItem(title: "🌙 每日凌晨定时全量整理（\(hh)）", action: #selector(onToggleNightlySchedule), keyEquivalent: "")
        nightlyItem.target = self
        nightlyItem.state = st.nightly_scan_enabled ? .on : .off
        menu.addItem(nightlyItem)

        let pauseItem = NSMenuItem(
            title: st.paused_remaining_sec > 0 ? "▶️ 立即恢复自动切换（暂停中）" : "⏸ 暂停自动切换 30 分钟",
            action: #selector(onTogglePause), keyEquivalent: ""
        )
        pauseItem.target = self
        menu.addItem(pauseItem)

        let clearQ = NSMenuItem(title: "🔓 清除隔离状态（当前隔离 \(st.quarantined_count) 个）", action: #selector(onClearQuarantine), keyEquivalent: "")
        clearQ.target = self
        clearQ.isEnabled = st.quarantined_count > 0
        menu.addItem(clearQ)

        menu.addItem(.separator())

        // Permissions, utilities & login item
        let axItem = NSMenuItem(
            title: st.ax_trusted ? "✅ 辅助功能权限：已授权（任意终端免权限调用）" : "⚠️ 辅助功能权限：未授权（点击打开系统设置）",
            action: #selector(onRequestAXPermission), keyEquivalent: ""
        )
        axItem.target = self
        menu.addItem(axItem)

        if !st.ax_trusted {
            let recheckAX = NSMenuItem(title: "🔄 重新检测辅助功能权限", action: #selector(onRecheckAXPermission), keyEquivalent: "")
            recheckAX.target = self
            menu.addItem(recheckAX)
        }

        let probeItem = NSMenuItem(title: "🩺 立即执行一次双目标探测", action: #selector(onProbeNow), keyEquivalent: "p")
        probeItem.target = self
        menu.addItem(probeItem)

        let loginItem = NSMenuItem(title: "🚀 开机自动启动", action: #selector(onToggleLoginItem), keyEquivalent: "")
        loginItem.target = self
        loginItem.state = st.login_item_enabled ? .on : .off
        menu.addItem(loginItem)

        let openDir = NSMenuItem(title: "📂 打开数据与日志目录", action: #selector(onOpenDataDir), keyEquivalent: "")
        openDir.target = self
        menu.addItem(openDir)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "退出 AutoAstrill", action: #selector(onQuit), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        statusItem.menu = menu
    }

    // MARK: - Actions

    @objc private func onRecoverNow() {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            _ = self?.engine.recoverNow(maxAttempts: 8, budgetSec: 90.0)
        }
    }

    @objc private func onCancelTask() {
        engine.cancelCurrentTask()
    }

    @objc private func onSwitchFavorite(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            _ = self?.engine.switchSingle(target: name)
        }
    }

    @objc private func onScanFavorites() {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "空闲整理收藏节点"
        let ret = engine.lastKnownFavorite()
        let after = ret.map { "完成后尝试回切最近推断的节点 \($0)。" } ?? "当前节点未知，结束后将停在最后测试的节点（若找到可用节点）。"
        alert.informativeText = "将依次实测最多 8 个未隔离收藏（每个约 3～13 秒，超时节点自动隔离 15 分钟），期间会切换当前连接。\n" + after
        alert.addButton(withTitle: "开始测速")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn {
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                guard let self = self else { return }
                let result = self.engine.scanFavorites(limit: 8, returnTo: ret)
                let count = result.tested.filter(\.ok).count
                let summary = result.message ?? "测试 \(result.tested.count) 个，可用 \(count) 个。"
                self.engine.notifyUser(title: "AutoAstrill 整理收藏完成", subtitle: "可用 \(count)/\(result.tested.count)", body: summary)
            }
        }
    }

    @objc private func onDiscoverNodes() {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "重新寻找可用节点（含地区服务器）"
        alert.informativeText = "将依次测试收藏节点及精选地区优先池（最多 16 个，优先 Asia/Americas 的 China 优化与 Supercharged 线路），自动切到最快的可用节点，并将发现的地区节点加入 AutoAstrill 精选池。期间会切换当前连接。"
        alert.addButton(withTitle: "开始寻找")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn {
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                _ = self?.engine.discoverWorkingNodes(limit: 16, regionalOnly: false, dryRun: false)
            }
        }
    }

    @objc private func onCurateNow() {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "全量整理并重选最优节点"
        alert.informativeText = "将对全部收藏节点 + 精选地区优先池逐一做双目标实测（约 5～8 分钟），更新延迟排名并把最优可用节点写入精选池，最后自动锁定到最快节点。期间会持续切换连接，可随时点「停止当前操作」。"
        alert.addButton(withTitle: "开始全量整理")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn {
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                _ = self?.engine.runFullCuration(includeRegional: true, switchToBest: true, isScheduled: false)
            }
        }
    }

    @objc private func onToggleNightlySchedule() {
        let snap = engine.statusSnapshot()
        let sub = snap.nightly_scan_enabled ? "off" : "on"
        let (_, msg, _) = engine.handleScheduleControl(subcommand: sub)
        engine.notifyUser(title: "AutoAstrill", subtitle: "定时全量整理", body: msg)
        updateTitleAndMenu()
    }

    @objc private func onToggleAuto() {
        let snap = engine.statusSnapshot()
        let (_, msg) = engine.handleAutoControl(subcommand: snap.auto_enabled ? "off" : "on")
        engine.notifyUser(title: "AutoAstrill", subtitle: "自动故障恢复设置已更新", body: msg)
        updateTitleAndMenu()
    }

    @objc private func onTogglePause() {
        let snap = engine.statusSnapshot()
        let sub = snap.paused_remaining_sec > 0 ? "resume" : "pause"
        let (_, msg) = engine.handleAutoControl(subcommand: sub, minutes: 30.0)
        engine.notifyUser(title: "AutoAstrill", subtitle: "自动故障恢复", body: msg)
        updateTitleAndMenu()
    }

    @objc private func onClearQuarantine() {
        _ = engine.handleAutoControl(subcommand: "clear-quarantine")
        updateTitleAndMenu()
    }

    @objc private func onRequestAXPermission() {
        // Open System Settings directly without spamming AXIsProcessTrustedWithOptions(prompt:)
        // simultaneously (which can cause macOS TCC to immediately flip a stale ad-hoc toggle).
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
            NSWorkspace.shared.open(url)
        }
        for delay in [2.0, 5.0, 10.0] {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                self?.engine.refreshFavoritesAsync()
                self?.updateTitleAndMenu()
            }
        }
    }

    @objc private func onRecheckAXPermission() {
        engine.refreshFavoritesAsync()
        updateTitleAndMenu()
    }

    @objc private func onProbeNow() {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            _ = self?.engine.runProbeNow()
        }
    }

    @objc private func onToggleLoginItem() {
        do { try CoreEngine.toggleLoginItem() }
        catch { NSAlert(error: error).runModal() }
        updateTitleAndMenu()
    }

    @objc private func onOpenDataDir() {
        NSWorkspace.shared.open(engine.runtimeDir)
    }

    @objc private func onQuit() {
        NSApp.terminate(nil)
    }
}

umask(0o077)
let isHeadless = CommandLine.arguments.contains("--headless")
let app = NSApplication.shared
app.setActivationPolicy(isHeadless ? .prohibited : .accessory)
let delegate = AutoAstrillMenuAppDelegate(headless: isHeadless)
app.delegate = delegate
app.run()
