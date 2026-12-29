import Foundation
import AppKit

final class CoreEngine {
    let runtimeDir: URL
    var stateFileURL: URL { runtimeDir.appendingPathComponent("state.json") }
    var eventsFileURL: URL { runtimeDir.appendingPathComponent("events.jsonl") }
    var lockFileURL: URL { runtimeDir.appendingPathComponent("service.lock") }
    var socketFileURL: URL { runtimeDir.appendingPathComponent("control.sock") }

    let ax: AstrillAXController
    let prober: RuntimeProber
    private var generation = 0
    private var automaticTask = false
    private let settle: () -> Void

    private let stateQueue = DispatchQueue(label: "org.autoastrill.menubar.state")
    private let workQueue = DispatchQueue(label: "org.autoastrill.menubar.work")
    private var monitoring = false
    private var monitorTimer: DispatchSourceTimer?

    private var state: PersistedState
    private var liveFavorites: [String] = []
    private var liveRegionalCount: Int = 0
    private var lastRuntime: RuntimeInfo?
    private var lastRound: ProbeRoundInfo?
    private var lastExitFingerprint: String? = nil  // strictly in-memory; never persisted!
    private var lastStatusLine: String = "初始化中..."

    private var busyTaskName: String? = nil
    private var cancelRequested: Bool = false
    private var onStateUpdated: (() -> Void)?

    init(runtimeDir: URL? = nil, ax: AstrillAXController = AstrillAXController(), prober: RuntimeProber = RuntimeProber(),
         settle: @escaping () -> Void = { Thread.sleep(forTimeInterval: 2) }) {
        self.settle = settle
        self.ax = ax
        self.prober = prober
        if let dir = runtimeDir {
            self.runtimeDir = dir
        } else if let env = ProcessInfo.processInfo.environment["AUTO_ASTRILL_HOME"], !env.isEmpty {
            self.runtimeDir = URL(fileURLWithPath: (env as NSString).expandingTildeInPath, isDirectory: true)
        } else {
            let appSup = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
                ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/Application Support", isDirectory: true)
            self.runtimeDir = appSup.appendingPathComponent("auto-astrill", isDirectory: true)
        }
        try? FileManager.default.createDirectory(at: self.runtimeDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        self.state = CoreEngine.loadState(from: self.runtimeDir.appendingPathComponent("state.json"))
        state.consecutive_round_failures = 0
        state.current_node = nil
    }

    func setUpdateHandler(_ handler: @escaping () -> Void) {
        self.onStateUpdated = handler
    }

    // MARK: - Persistence & Single-Writer Lock

    private static func loadState(from url: URL) -> PersistedState {
        guard let data = try? Data(contentsOf: url),
              let decoded = try? JSONDecoder().decode(PersistedState.self, from: data),
              decoded.schema_version == 2 else {
            return PersistedState()
        }
        return decoded
    }

    @discardableResult
    private func saveStateLocked() -> Bool {
        do {
            try JSONEncoder().encode(state).write(to: stateFileURL, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: stateFileURL.path)
            return true
        } catch {
            state.auto_enabled = false
            lastStatusLine = "状态保存失败，已停止自动恢复"
            return false
        }
    }

    // The server holds service.lock for its lifetime. Reserve the whole operation,
    // including preflight and any return trip, before doing blocking work.
    private func begin(_ label: String, automatic: Bool = false, expected: Int? = nil) -> Bool {
        let admitted = stateQueue.sync { () -> Bool in
            guard busyTaskName == nil, expected == nil || expected == generation else { return false }
            generation += 1
            busyTaskName = label
            automaticTask = automatic
            cancelRequested = false
            return true
        }
        if admitted { notifyUpdated() }
        return admitted
    }

    private func finish() {
        stateQueue.sync {
            busyTaskName = nil
            automaticTask = false
        }
        notifyUpdated()
    }

    private var cancelled: Bool { stateQueue.sync { cancelRequested } }
    private var busy: SwitchAPIResult {
        SwitchAPIResult(ok: false, action: "busy", message: "已有操作执行中，请稍后再试", attempts: [])
    }

    private let eventLock = NSLock()

    private func appendEvent(type: String) {
        eventLock.lock()
        defer { eventLock.unlock() }
        let record: [String: Any] = ["timestamp": Date().timeIntervalSince1970, "event_type": type]
        guard JSONSerialization.isValidJSONObject(record),
              let data = try? JSONSerialization.data(withJSONObject: record),
              let line = String(data: data, encoding: .utf8) else { return }

        let url = eventsFileURL
        if let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
           let size = attrs[.size] as? Int, size > 2 * 1024 * 1024 {
            let rotated = runtimeDir.appendingPathComponent("events-previous.jsonl")
            guard rename(url.path, rotated.path) == 0 else { return }
        }
        let fd = open(url.path, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { return }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? file.close() }
        guard fchmod(fd, 0o600) == 0 else { return }
        try? file.write(contentsOf: Data((line + "\n").utf8))
    }

    func readRecentEvents(limit: Int) -> [[String: Any]] {
        eventLock.lock()
        defer { eventLock.unlock() }
        guard let text = try? String(contentsOf: eventsFileURL, encoding: .utf8) else { return [] }
        let lines = text.split(separator: "\n").suffix(max(1, limit))
        var out: [[String: Any]] = []
        for l in lines {
            if let d = l.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
                out.append(obj)
            }
        }
        return out
    }

    func notifyUser(title: String, subtitle: String, body: String) {
        guard Bundle.main.bundleIdentifier == "org.autoastrill.menubar", !CommandLine.arguments.contains("--headless") else { return }
        let script = "on run argv\n display notification (item 3 of argv) with title (item 1 of argv) subtitle (item 2 of argv)\nend run"
        DispatchQueue.global(qos: .utility).async {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            p.arguments = ["-e", script, title, subtitle, String(body.prefix(160))]
            try? p.run()
        }
    }

    // MARK: - Lifecycle & Periodic Monitor

    func startBackgroundMonitoring() {
        stateQueue.sync { monitoring = true }
        refreshFavoritesAsync()
        let timer = DispatchSource.makeTimerSource(queue: workQueue)
        timer.schedule(deadline: .now() + 2.0, repeating: 20.0)
        timer.setEventHandler { [weak self] in
            self?.runMonitorTick()
        }
        self.monitorTimer = timer
        timer.resume()
    }

    func stopBackgroundMonitoring() {
        stateQueue.sync { monitoring = false; generation += 1 }
        monitorTimer?.cancel()
        monitorTimer = nil
    }

    func refreshFavoritesAsync() {
        workQueue.async { [weak self] in _ = self?.refreshFavorites() }
    }

    @discardableResult
    func refreshFavorites() -> Result<LiveFavoritesInfo, AXControlError> {
        let result = ax.fetchLiveFavorites()
        stateQueue.sync {
            let info = try? result.get()
            liveFavorites = info?.favorites ?? []
            liveRegionalCount = info?.uniqueRegionalNames ?? 0
            for (index, name) in liveFavorites.enumerated() {
                state.nodes[name, default: NodeHealthRecord(name: name, favorite_order: index)].favorite_order = index
            }
        }
        notifyUpdated()
        return result
    }

    // MARK: - V2 Recovery-First Ranking

    private func rankingRowLocked(for name: String, now: Double) -> FavoriteRankingRow {
        var rec = state.nodes[name] ?? NodeHealthRecord(name: name, favorite_order: 9999)
        rec.prune(now: now)

        // Deduplicate max 1 sample per incident_id
        var byInc: [String: SwitchRecoverySample] = [:]
        var unkeyed: [SwitchRecoverySample] = []
        for s in rec.recovery_samples where s.confirmed_node_changed {
            if !s.incident_id.isEmpty { byInc[s.incident_id] = s }
            else { unkeyed.append(s) }
        }
        let dedup = Array(byInc.values) + unkeyed
        let validAtt = dedup.count
        let confirmed = dedup.filter { $0.dual_verify_ok && $0.confirmed_node_changed }
        let succCount = confirmed.count
        let times = confirmed.compactMap(\.recovery_ms).sorted()
        var medianMs: Double? = nil
        if !times.isEmpty {
            let mid = times.count / 2
            medianMs = times.count % 2 == 0 ? (times[mid - 1] + times[mid]) / 2.0 : times[mid]
        }

        let dayAgo = now - 86400.0
        let hasRecentSucc = confirmed.contains { $0.timestamp >= dayAgo }
        let hasRecentSample = dedup.contains { $0.timestamp >= dayAgo }
        let tier: Int
        if hasRecentSucc { tier = 0 }
        else if validAtt == 0 || !hasRecentSample { tier = 1 }
        else { tier = 2 }

        let smooth = Double(succCount + 1) / Double(validAtt + 2)
        let onlineSlice = Array(rec.recent_results.suffix(20))
        let onlineRate = onlineSlice.isEmpty ? 0.5 : Double(onlineSlice.filter { $0 }.count) / Double(onlineSlice.count)
        let qRem = max(0.0, rec.blacklisted_until - now)

        return FavoriteRankingRow(
            name: name,
            tier: tier,
            smooth_recovery_rate: (smooth * 10000.0).rounded() / 10000.0,
            recovery_successes: succCount,
            recovery_attempts: validAtt,
            median_recovery_ms: medianMs,
            last_success_at: rec.last_ok_at,
            online_success_rate: (onlineRate * 1000.0).rounded() / 1000.0,
            ewma_rtt_ms: rec.ewma_rtt_ms,
            quarantined_remaining_sec: (qRem * 10.0).rounded() / 10.0,
            favorite_order: rec.favorite_order
        )
    }

    private static func ranksBefore(_ a: FavoriteRankingRow, _ b: FavoriteRankingRow) -> Bool {
        if a.tier != b.tier { return a.tier < b.tier }
        if a.smooth_recovery_rate != b.smooth_recovery_rate {
            return a.smooth_recovery_rate > b.smooth_recovery_rate
        }
        switch (a.median_recovery_ms, b.median_recovery_ms) {
        case let (ma?, mb?) where ma != mb:
            return ma < mb
        case (.some, nil): return true
        case (nil, .some): return false
        default: return a.favorite_order < b.favorite_order
        }
    }

    func rankedFavorites(includeQuarantined: Bool = false, exclude: Set<String> = []) -> [FavoriteRankingRow] {
        return stateQueue.sync {
            let now = Date().timeIntervalSince1970
            let names = liveFavorites
            var rows: [FavoriteRankingRow] = []
            for n in names where !exclude.contains(n) {
                let row = rankingRowLocked(for: n, now: now)
                if !includeQuarantined && row.quarantined_remaining_sec > 0 { continue }
                rows.append(row)
            }
            return rows.sorted(by: Self.ranksBefore)
        }
    }

    // MARK: - Quarantine & Cooldown Helpers

    private func quarantineStepSec(consecutiveFails: Int) -> Double {
        let steps: [Double] = [900.0, 1800.0, 3600.0]  // 15m -> 30m -> 60m
        let idx = min(max(0, consecutiveFails - 1), steps.count - 1)
        return steps[idx]
    }

    private func isPausedLocked(now: Double) -> Bool {
        state.paused_until > now
    }

    private func cooldownRemainingLocked(now: Double) -> Double {
        guard state.last_switch_at > 0 else { return 0.0 }
        return max(0.0, 300.0 - (now - state.last_switch_at))
    }

    // MARK: - Periodic Background Tick (V2 Automatic Failover)

    func runMonitorTick() {
        let (epoch, prevFP, busy) = stateQueue.sync { (generation, lastExitFingerprint, busyTaskName != nil) }
        guard !busy else { return }
        let rt = prober.detectRuntime()
        let (round, fp) = prober.runProbeRound(runtime: rt, preExitFingerprint: prevFP)
        if round.all_targets_timed_out || stateQueue.sync(execute: { liveFavorites.isEmpty }) {
            refreshFavorites()
        }
        let decision = stateQueue.sync { () -> (String, String, [String])? in
            guard epoch == generation else { return nil }
            if lastRuntime?.effective_proxy_port != rt.effective_proxy_port || rt.path_ambiguous || round.exit_changed_since_prev {
                state.current_node = nil
                lastExitFingerprint = nil
                state.consecutive_round_failures = 0
            }
            lastRuntime = rt
            lastRound = round
            if let fp = fp { lastExitFingerprint = fp }
            let now = Date().timeIntervalSince1970
            let d = evaluateRoundLocked(round: round, now: now, autoOn: state.auto_enabled && !isPausedLocked(now: now))
            lastStatusLine = d.message
            guard saveStateLocked() else { return nil }
            return (d.action, d.message, d.candidates)
        }
        notifyUpdated()
        guard let (action, message, candidates) = decision else { return }
        if action.hasPrefix("alert_") { appendEvent(type: action) }
        guard !candidates.isEmpty, begin(message, automatic: true, expected: epoch) else { return }
        defer { finish() }
        let inc = stateQueue.sync { () -> IncidentState in
            let current = state.incident ?? IncidentState(incident_id: UUID().uuidString,
                started_at: Date().timeIntervalSince1970, attempts_used: 0, max_attempts: 3,
                budget_sec: 60, tried_nodes: [], last_error: "")
            state.incident = current
            return current
        }
        _ = executeAttemptSequence(candidates: candidates, incidentId: inc.incident_id,
            budgetSec: inc.budgetRemaining(now: Date().timeIntervalSince1970),
            preExitFP: fp ?? prevFP, expectedPort: rt.effective_proxy_port, automatic: true)
    }

    private func evaluateRoundLocked(
        round: ProbeRoundInfo,
        now: Double,
        autoOn: Bool
    ) -> (action: String, message: String, shouldSwitch: Bool, candidates: [String]) {
        if !round.all_targets_timed_out || round.round_incomplete || round.targets.count < 2 { state.consecutive_round_failures = 0 }
        if round.mode != "openweb" {
            state.consecutive_round_failures = 0
            return ("paused_mode", "当前模式 \(round.mode)（仅 OpenWeb 明确路径支持探活切换）", false, [])
        }
        if round.path_ambiguous {
            state.consecutive_round_failures = 0
            return ("paused_ambiguous", "代理端口存在歧义，暂停自动切换", false, [])
        }
        if round.local_control != "ok" {
            state.consecutive_round_failures = 0
            return ("paused_offline", "本地对照网络异常（\(round.local_control)），暂停自动切换", false, [])
        }
        if round.round_incomplete || round.targets.count < 2 {
            return ("noop", "探测未完整结束（unknown），不计入故障轮次", false, [])
        }
        if let nonSwitchMsg = prober.isNonSwitchable(round) {
            return ("alert_cert", nonSwitchMsg, false, [])
        }
        if round.all_targets_ok {
            state.consecutive_round_failures = 0
            if state.incident != nil { state.last_switch_at = now }
            state.incident = nil
            let nodeKey = state.current_node ?? "__active__"
            var rec = state.nodes[nodeKey] ?? NodeHealthRecord(name: nodeKey, favorite_order: 9999)
            rec.total_probes += 1
            rec.success_probes += 1
            rec.recent_results.append(true)
            if rec.recent_results.count > 30 { rec.recent_results.removeFirst() }
            rec.consecutive_failures = 0
            rec.last_ok_at = now
            rec.last_error_kind = "none"
            if let rtt = round.primaryRttMs {
                rec.last_rtt_ms = rtt
                rec.ewma_rtt_ms = rec.ewma_rtt_ms == nil ? rtt : (0.35 * rtt + 0.65 * rec.ewma_rtt_ms!)
            }
            state.nodes[nodeKey] = rec
            if let rtt = round.primaryRttMs, rtt >= 1500.0 {
                return ("alert_slow", "连接可用但偏慢（\(Int(rtt)) ms），粘性模式仅提示不切节点", false, [])
            }
            return ("healthy", "正常（\(Int(round.primaryRttMs ?? 0)) ms）", false, [])
        }
        if round.targets.contains(where: \.ok) {
            return ("alert_site", "单目标异常、另一目标正常，暂不轮换节点", false, [])
        }
        if !round.all_targets_timed_out {
            return ("alert_site", "非超时异常，暂不轮换节点", false, [])
        }

        // Both independent targets timed out while local control == ok
        state.consecutive_round_failures += 1
        let nodeKey = state.current_node ?? "__active__"
        var rec = state.nodes[nodeKey] ?? NodeHealthRecord(name: nodeKey, favorite_order: 9999)
        rec.total_probes += 1
        rec.recent_results.append(false)
        if rec.recent_results.count > 30 { rec.recent_results.removeFirst() }
        rec.consecutive_failures = state.consecutive_round_failures
        rec.last_fail_at = now
        rec.last_error_kind = round.targets.first?.error_kind ?? "timeout"
        state.nodes[nodeKey] = rec

        if state.consecutive_round_failures < 3 {
            scheduleFastRecheck()
            return ("degraded", "双目标超时（第 \(state.consecutive_round_failures)/3 轮），加速复检中", false, [])
        }

        let cdRem = cooldownRemainingLocked(now: now)
        if cdRem > 0 {
            return ("cooldown", "处于恢复冷却期（剩余 \(Int(cdRem))s），暂停自动切换", false, [])
        }
        if !autoOn {
            return ("disabled", "双目标连续 3 轮超时（自动故障恢复已关闭，可点击「一键恢复网络」）", false, [])
        }
        if let inc = state.incident, !inc.canAttempt(now: now) {
            return ("budget_exhausted", "当前故障预算已耗尽（\(inc.attempts_used)/\(inc.max_attempts) 次），停止自动点击", false, [])
        }

        var excl = Set<String>()
        if let cur = state.current_node { excl.insert(cur) }
        if let inc = state.incident { excl.formUnion(inc.tried_nodes) }
        let names = liveFavorites
        let ranked = names.filter { !excl.contains($0) }.map { rankingRowLocked(for: $0, now: now) }
            .filter { $0.quarantined_remaining_sec == 0 }
            .sorted(by: Self.ranksBefore)
        guard let best = ranked.first else {
            return ("exhausted", "无未隔离的可用收藏候选节点", false, [])
        }
        let remAttempts = (state.incident?.max_attempts ?? 3) - (state.incident?.attempts_used ?? 0)
        let picks = Array(ranked.prefix(max(1, remAttempts)).map(\.name))
        return ("switch", "连续 3 轮双目标超时，自动切换至 \(best.name)", true, picks)
    }

    private func scheduleFastRecheck() {
        guard monitoring else { return }
        let epoch = generation
        workQueue.asyncAfter(deadline: .now() + 2.0) { [weak self] in
            guard let self = self, self.stateQueue.sync(execute: { self.generation == epoch && (1...2).contains(self.state.consecutive_round_failures) }) else { return }
            self.runMonitorTick()
        }
    }

    // MARK: - Core Attempt Execution & Post-Switch Dual Verification

    private func executeAttemptSequence(
        candidates: [String], incidentId: String, budgetSec: Double,
        preExitFP: String?, expectedPort: Int?, automatic: Bool = false, creditStats: Bool = true
    ) -> SwitchAPIResult {
        let deadline = prober.monotonicNow() + budgetSec
        var baseline = preExitFP
        var attempts: [AttemptSummary] = []
        func result(_ action: String, _ message: String, ok: Bool = false) -> SwitchAPIResult {
            stateQueue.sync { lastStatusLine = message }
            appendEvent(type: action)
            if automatic { notifyUser(title: "AutoAstrill", subtitle: "自动恢复", body: message) }
            return SwitchAPIResult(ok: ok, action: action, message: message, attempts: attempts)
        }
        func aligned(_ rt: RuntimeInfo) -> Bool {
            rt.mode == "openweb" && !rt.path_ambiguous && expectedPort != nil && rt.effective_proxy_port == expectedPort
        }
        for target in candidates {
            guard !cancelled, aligned(prober.detectRuntime()) else {
                return result("switch_user_aborted", "操作已取消或代理路径变化，停止切换")
            }
            let start = prober.monotonicNow()
            guard start < deadline else { return result("budget_exhausted", "恢复时间预算已耗尽") }
            let click = ax.pressFavorite(target) {
                guard aligned(self.prober.detectRuntime()) else { return false }
                return self.stateQueue.sync {
                    let now = Date().timeIntervalSince1970
                    guard !self.cancelRequested, self.prober.monotonicNow() < deadline else { return false }
                    if automatic {
                        guard self.state.auto_enabled, !self.isPausedLocked(now: now),
                              var inc = self.state.incident, inc.incident_id == incidentId,
                              inc.canAttempt(now: now), !inc.tried_nodes.contains(target) else { return false }
                        inc.attempts_used += 1
                        inc.tried_nodes.append(target)
                        self.state.incident = inc
                    }
                    self.state.current_node = nil
                    self.state.consecutive_round_failures = 0
                    self.lastExitFingerprint = nil
                    return self.saveStateLocked()
                }
            }
            if case .failure(let error) = click {
                attempts.append(AttemptSummary(to_node: target, control_succeeded: false, dual_verify_ok: false,
                    exit_changed: nil, recovery_ms: nil, detail: error.localizedDescription))
                return result("switch_control_error", error.localizedDescription)
            }
            settle()
            guard !cancelled else { return result("switch_user_aborted", "已停止复验") }
            let rt = prober.detectRuntime()
            guard aligned(rt) else { return result("switch_user_aborted", "代理路径已变化") }
            var (round, fp) = prober.runProbeRound(runtime: rt, preExitFingerprint: baseline, checkTrace: true)
            // Allow one transient outage while OpenWeb settles. Never retry partial or policy failures.
            if round.all_targets_timed_out && round.local_control == "ok" && !round.round_incomplete &&
                prober.monotonicNow() < min(start + 12, deadline) {
                guard !cancelled, aligned(prober.detectRuntime()) else {
                    return result("switch_user_aborted", "复验已中止")
                }
                (round, fp) = prober.runProbeRound(runtime: rt, preExitFingerprint: baseline, checkTrace: true)
            }
            let elapsed = (prober.monotonicNow() - start) * 1000
            let changed = baseline.flatMap { old in fp.map { $0 != old } }
            let now = Date().timeIntervalSince1970
            func record(_ message: String) {
                attempts.append(AttemptSummary(to_node: target, control_succeeded: true,
                    dual_verify_ok: round.all_targets_ok, exit_changed: changed, recovery_ms: elapsed, detail: message))
            }
            guard aligned(prober.detectRuntime()), !cancelled else {
                return result("switch_user_aborted", "复验期间已取消或路径变化，不记分")
            }
            stateQueue.sync {
                lastRound = round
                lastRuntime = rt
                lastExitFingerprint = fp
            }
            guard round.local_control == "ok", !round.round_incomplete, round.targets.count >= 2,
                  round.all_targets_ok || round.all_targets_timed_out else {
                let message = prober.isNonSwitchable(round) ?? "本地对照异常、复验不完整或非双超时，停止切换且不记分"
                record(message)
                return result("switch_inconsistent", message)
            }
            let healthy = round.all_targets_ok
            let confirmed = changed == true
            let saved = stateQueue.sync { () -> Bool in
                if healthy {
                    state.incident = nil
                    state.last_switch_at = now
                    state.consecutive_round_failures = 0
                }
                state.current_node = confirmed ? target : nil
                if confirmed && creditStats {
                    var rec = state.nodes[target] ?? NodeHealthRecord(name: target, favorite_order: 9999)
                    rec.prune(now: now)
                    rec.recovery_samples.removeAll { $0.incident_id == incidentId }
                    let kind = healthy ? "none" : round.targets[0].error_kind
                    rec.recovery_samples.append(SwitchRecoverySample(timestamp: now, incident_id: incidentId,
                        confirmed_node_changed: true, dual_verify_ok: healthy,
                        recovery_ms: healthy ? elapsed : nil, error_kind: kind))
                    rec.last_switch_at = now
                    rec.last_error_kind = kind
                    if healthy {
                        rec.last_ok_at = now
                        rec.consecutive_confirmed_switch_failures = 0
                        rec.blacklisted_until = 0
                    } else {
                        rec.last_fail_at = now
                        rec.consecutive_confirmed_switch_failures += 1
                        rec.blacklisted_until = now + quarantineStepSec(consecutiveFails: rec.consecutive_confirmed_switch_failures)
                    }
                    state.nodes[target] = rec
                }
                return saveStateLocked()
            }
            guard saved else { return result("storage_error", "写入状态失败，停止切换") }
            if healthy {
                let message = confirmed ? "\(target) 双目标通过，出口变化，耗时 \(Int(elapsed)) ms" : "双目标已恢复，未确认切入 \(target)，不记分"
                record(message)
                return result(confirmed ? "switch_verified" : "switch_self_healed", message, ok: true)
            }
            let message = confirmed && creditStats ? "\(target) 双目标超时，已隔离" : "双目标超时，未确认切入 \(target)，未隔离"
            record(message)
            appendEvent(type: "verify_timeout")
            baseline = fp
        }
        return result("candidates_exhausted", attempts.last?.detail ?? "没有可用收藏")
    }

    // MARK: - Public Operations (Menu Bar & IPC API)

    func statusSnapshot() -> StatusSnapshot {
        return stateQueue.sync {
            let now = Date().timeIntervalSince1970
            let pausedRem = max(0.0, state.paused_until - now)
            let qCount = state.nodes.values.filter { $0.blacklisted_until > now }.count
            return StatusSnapshot(
                pid: ProcessInfo.processInfo.processIdentifier,
                ax_trusted: ax.isProcessTrusted(),
                auto_enabled: state.auto_enabled,
                paused_remaining_sec: (pausedRem * 10.0).rounded() / 10.0,
                mode: lastRuntime?.mode ?? "unknown",
                proxy_port: lastRuntime?.effective_proxy_port,
                path_ambiguous: lastRuntime?.path_ambiguous ?? false,
                last_known_favorite: state.current_node,
                last_round: lastRound,
                favorites_count: liveFavorites.count,
                quarantined_count: qCount,
                cooldown_remaining_sec: (cooldownRemainingLocked(now: now) * 10.0).rounded() / 10.0,
                consecutive_round_failures: state.consecutive_round_failures,
                busy_task: busyTaskName,
                last_status_line: lastStatusLine,
                login_item_enabled: Self.isLoginItemEnabled()
            )
        }
    }

    func runProbeNow() -> ProbeRoundInfo {
        let rt = prober.detectRuntime()
        let (prev, epoch) = stateQueue.sync { (lastExitFingerprint, generation) }
        let (round, newFP) = prober.runProbeRound(runtime: rt, preExitFingerprint: prev, timeoutOverride: 4.0, checkTrace: false)
        stateQueue.sync {
            guard generation == epoch, busyTaskName == nil else { return }
            if round.exit_changed_since_prev || lastRuntime?.effective_proxy_port != rt.effective_proxy_port { state.current_node = nil }
            self.lastRuntime = rt
            self.lastRound = round
            if let fp = newFP { self.lastExitFingerprint = fp }
        }
        notifyUpdated()
        return round
    }

    func recoverNow(maxAttempts: Int = 5, budgetSec: Double = 60, dryRun: Bool = false) -> SwitchAPIResult {
        guard begin("一键恢复网络") else { return busy }
        defer { finish() }
        let start = prober.monotonicNow()
        let rt = prober.detectRuntime()
        let prev = stateQueue.sync { lastExitFingerprint }
        let (round, fp) = prober.runProbeRound(runtime: rt, preExitFingerprint: prev, checkTrace: true)
        guard round.local_control == "ok", !round.round_incomplete, round.targets.count >= 2 else {
            return SwitchAPIResult(ok: false, action: "paused", message: "代理路径、本地对照或探测异常，未切换", attempts: [])
        }
        if round.all_targets_ok {
            if !dryRun {
                stateQueue.sync {
                    lastRound = round
                    lastRuntime = rt
                    lastExitFingerprint = fp
                    if state.incident != nil { state.last_switch_at = Date().timeIntervalSince1970 }
                    state.incident = nil
                    state.consecutive_round_failures = 0
                    saveStateLocked()
                }
            }
            return SwitchAPIResult(ok: true, action: "already_healthy", message: "双目标正常，无需切换", attempts: [])
        }
        guard round.all_targets_timed_out else {
            return SwitchAPIResult(ok: false, action: "paused", message: prober.isNonSwitchable(round) ?? "未发生双目标超时，未切换", attempts: [])
        }
        if case .failure(let error) = refreshFavorites() {
            return SwitchAPIResult(ok: false, action: "switch_control_error", message: error.localizedDescription, attempts: [])
        }
        let picks = rankedFavorites(exclude: Set([lastKnownFavorite()].compactMap { $0 })).prefix(max(0, maxAttempts)).map(\.name)
        guard !picks.isEmpty else {
            return SwitchAPIResult(ok: false, action: "candidates_exhausted", message: "无可用收藏", attempts: [])
        }
        if dryRun {
            let ok = picks.allSatisfy { (try? ax.previewFavorite($0).get()) != nil }
            return SwitchAPIResult(ok: ok, action: "dry_run_switch", message: ok ? picks.joined(separator: " → ") : "预检失败", attempts: [])
        }
        return executeAttemptSequence(candidates: picks, incidentId: UUID().uuidString,
            budgetSec: budgetSec - (prober.monotonicNow() - start), preExitFP: fp ?? prev, expectedPort: rt.effective_proxy_port)
    }

    func switchSingle(target: String, dryRun: Bool = false) -> SwitchAPIResult {
        guard begin("切换收藏节点") else { return busy }
        defer { finish() }
        switch ax.previewFavorite(target) {
        case .failure(let error):
            return SwitchAPIResult(ok: false, action: "switch_control_error", message: error.localizedDescription, attempts: [])
        case .success(let path):
            if dryRun { return SwitchAPIResult(ok: true, action: "dry_run_switch", message: path, attempts: []) }
        }
        let rt = prober.detectRuntime()
        let (_, fp) = prober.runProbeRound(runtime: rt, preExitFingerprint: nil, timeoutOverride: 2.5, checkTrace: true)
        return executeAttemptSequence(candidates: [target], incidentId: UUID().uuidString,
            budgetSec: 25, preExitFP: fp, expectedPort: rt.effective_proxy_port)
    }

    func scanFavorites(limit: Int = 8, returnTo: String? = nil) -> ScanAPIResult {
        var tested: [ScanItem] = []
        func failed(_ message: String) -> ScanAPIResult {
            ScanAPIResult(message: message, ok: false, tested: tested, returned_to: nil, returned_ok: nil)
        }
        guard begin("整理收藏节点") else { return failed(busy.message) }
        defer { finish() }
        if case .failure(let error) = refreshFavorites() { return failed(error.localizedDescription) }
        if let ret = returnTo, case .failure(let error) = ax.previewFavorite(ret) { return failed(error.localizedDescription) }
        let targets = rankedFavorites().prefix(max(0, limit)).map(\.name)
        guard !targets.isEmpty else { return failed("无可用收藏") }
        let rt = prober.detectRuntime()
        let (initial, initialFP) = prober.runProbeRound(runtime: rt, preExitFingerprint: nil, checkTrace: true)
        guard initial.local_control == "ok", initial.all_targets_ok || initial.all_targets_timed_out else {
            return failed("请先检查代理路径、本地网络和双目标探测")
        }
        var fp = initialFP
        let id = UUID().uuidString
        for name in targets {
            let res = executeAttemptSequence(candidates: [name], incidentId: id, budgetSec: 15,
                preExitFP: fp, expectedPort: rt.effective_proxy_port)
            let rtt = stateQueue.sync { lastRound?.primaryRttMs }
            let confirmed = res.action == "switch_verified"
            tested.append(ScanItem(name: name, ok: confirmed, rtt_ms: confirmed ? rtt : nil,
                recovery_ms: confirmed ? res.attempts?.last?.recovery_ms : nil, detail: res.message))
            if cancelled || (!res.ok && res.action != "candidates_exhausted") { return failed(res.message) }
            fp = stateQueue.sync { lastExitFingerprint }
        }
        var returned: Bool?
        if let ret = returnTo {
            if cancelled { return failed("操作已取消") }
            if lastKnownFavorite() == ret && tested.last?.ok == true { returned = true }
            else {
                let res = executeAttemptSequence(candidates: [ret], incidentId: id, budgetSec: 15,
                    preExitFP: fp, expectedPort: rt.effective_proxy_port, creditStats: false)
                returned = res.action == "switch_verified"
            }
        }
        return ScanAPIResult(ok: tested.contains(where: \.ok) && returned != false, tested: tested,
            returned_to: returnTo, returned_ok: returned)
    }

    func handleAutoControl(subcommand: String, minutes: Double = 30.0) -> (Bool, String) {
        defer { notifyUpdated() }
        return stateQueue.sync {
            let now = Date().timeIntervalSince1970
            generation += 1
            if ["off", "pause"].contains(subcommand) && automaticTask { cancelRequested = true }
            if subcommand != "clear-quarantine" { state.consecutive_round_failures = 0 }
            switch subcommand {
            case "on":
                state.auto_enabled = true
                state.paused_until = 0.0
                guard saveStateLocked() else { return (false, lastStatusLine) }
                return (true, "已开启自动故障恢复（连续 3 轮双目标超时且本地对照正常时触发）")
            case "off":
                state.auto_enabled = false
                guard saveStateLocked() else { return (false, lastStatusLine) }
                return (true, "已关闭自动故障恢复（仍保留只读巡检与一键恢复）")
            case "pause":
                let sec = max(1.0, minutes) * 60.0
                state.paused_until = now + sec
                guard saveStateLocked() else { return (false, lastStatusLine) }
                return (true, "已暂停自动故障恢复 \(Int(minutes)) 分钟")
            case "resume":
                state.paused_until = 0.0
                guard saveStateLocked() else { return (false, lastStatusLine) }
                return (true, "已恢复自动故障恢复")
            case "clear-quarantine":
                for k in state.nodes.keys {
                    state.nodes[k]?.blacklisted_until = 0.0
                    state.nodes[k]?.consecutive_confirmed_switch_failures = 0
                }
                guard saveStateLocked() else { return (false, lastStatusLine) }
                return (true, "已清除所有节点的隔离状态")
            default:
                return (false, "未知控制指令：\(subcommand)")
            }
        }
    }

    func cancelCurrentTask() {
        stateQueue.sync { generation += 1; cancelRequested = true }
    }

    func lastKnownFavorite() -> String? {
        stateQueue.sync { state.current_node }
    }

    func uniqueRegionalCount() -> Int {
        stateQueue.sync { liveRegionalCount }
    }

    private func notifyUpdated() {
        if let cb = onStateUpdated {
            DispatchQueue.main.async { cb() }
        }
    }

    // MARK: - Login Item (LaunchAgent)

    private static var loginPlistURL: URL {
        URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent("Library/LaunchAgents/org.autoastrill.menubar.plist")
    }

    static func isLoginItemEnabled() -> Bool {
        FileManager.default.fileExists(atPath: loginPlistURL.path)
    }

    static func toggleLoginItem() throws {
        if isLoginItemEnabled() {
            try FileManager.default.removeItem(at: loginPlistURL)
            return
        }
        let exe = Bundle.main.executablePath ?? ProcessInfo.processInfo.arguments[0]
        let plist: [String: Any] = [
            "Label": "org.autoastrill.menubar",
            "ProgramArguments": [exe],
            "RunAtLoad": true,
            "KeepAlive": false
        ]
        let data = try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
        try FileManager.default.createDirectory(at: loginPlistURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        try data.write(to: loginPlistURL, options: .atomic)
    }
}
