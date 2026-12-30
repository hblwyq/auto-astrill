import Foundation

final class FakeAX: AstrillAXController {
    var clicks = [String]()
    var beforePress: (() -> Void)?
    var denyTarget: String? = nil
    override func fetchLiveFavorites() -> Result<LiveFavoritesInfo, AXControlError> {
        .success(LiveFavoritesInfo(favorites: ["A", "B", "C", "D"], uniqueRegionalNames: 4, enabledPressEntries: 4))
    }
    override func previewFavorite(_ name: String) -> Result<String, AXControlError> { .success(name) }
    override func pressFavorite(_ name: String, authorize: () -> Bool) -> Result<Void, AXControlError> {
        beforePress?()
        guard authorize() else { return .failure(.operationStopped) }
        if name == denyTarget { return .failure(.permissionDenied) }
        clicks.append(name)
        return .success(())
    }
}

final class FakeProber: RuntimeProber {
    let system = "HTTPEnable : 1\nHTTPPort : 3213\nHTTPProxy : 127.0.0.1"
    let proc = "123 /Applications/Astrill.app/Contents/MacOS/openweb --proxy-port 3213"
    // Each sample is (target1_rc, target2_rc, exit_fingerprint)
    var step = ""
    var samples: [(Int32, Int32, String?)] = []
    override func detectRuntime() -> RuntimeInfo { parseRuntime(system, proc) }
    override func checkLocalControl() -> String { "ok" }
    override func runProbeRound(runtime: RuntimeInfo, preExitFingerprint: String?, timeoutOverride: Double?, checkTrace: Bool) -> (ProbeRoundInfo, String?) {
        precondition(!samples.isEmpty, "FakeProber ran out of samples at step=\(step) remaining_calls")
        let (rc1, rc2, fp) = samples.removeFirst()
        func make(_ alias: String, _ rc: Int32) -> TargetProbeInfo {
            let target = classify(rc: rc, meta: ["http_connect": "200", "http_code": rc == 0 ? "204" : "000"],
                stderr: "", viaProxy: true, alias: alias, host: "example.org", expectedCode: 204, expectedContains: "", body: "")
            if rc == 60 { precondition(target.error_kind == "tls_cert_error") }
            if rc == 56 { precondition(target.error_kind == "dns_or_network") }
            return target
        }
        let t1 = make("google-204", rc1)
        let t2 = make("cloudflare-204", rc2)
        let targets = [t1, t2]
        let allOk = targets.allSatisfy(\.ok)
        let allTimedOut = targets.allSatisfy { isTimeoutKind($0.error_kind) }
        return (ProbeRoundInfo(mode: "openweb", proxy_port: 3213, path_ambiguous: false, local_control: "ok",
            targets: targets, all_targets_ok: allOk, all_targets_timed_out: allTimedOut,
            round_incomplete: false, elapsed_ms: 1, exit_changed_since_prev: false, timestamp: 1), fp)
    }
}

@main struct NativeTests {
    static func main() throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1])
        let legacyDir = root.appendingPathComponent("legacy")
        try FileManager.default.createDirectory(at: legacyDir, withIntermediateDirectories: true)
        // Verify legacy v2 state.json (missing new fields) decodes cleanly!
        let legacyJSON = #"{"schema_version":2,"auto_enabled":true,"nodes":{"A":{"name":"A","favorite_order":0}}}"#
        try legacyJSON.write(to: legacyDir.appendingPathComponent("state.json"), atomically: true, encoding: .utf8)
        let legacyEngine = CoreEngine(runtimeDir: legacyDir, ax: FakeAX(), prober: FakeProber(), settle: {})
        precondition(legacyEngine.statusSnapshot().auto_enabled == true)

        let ax = FakeAX(), p = FakeProber()
        func engine() -> CoreEngine { CoreEngine(runtimeDir: root, ax: ax, prober: p, settle: {}) }
        let e = engine()
        func state() throws -> PersistedState {
            try JSONDecoder().decode(PersistedState.self, from: Data(contentsOf: e.stateFileURL))
        }
        precondition(!p.detectRuntime().path_ambiguous)
        precondition(p.parseRuntime(p.system + "\nHTTPSEnable : 1\nHTTPSProxy : 127.0.0.1\nHTTPSPort : 1234", p.proc).path_ambiguous)
        precondition(p.parseRuntime("", p.proc).path_ambiguous)

        p.step = "1"
        // 1. Cert error (60) and network reset (56) must NEVER trigger recoverNow!
        p.samples = [(60, 60, nil), (56, 56, nil)]
        precondition(!e.recoverNow().ok && !e.recoverNow().ok && ax.clicks.isEmpty)

        p.step = "2"
        // 2. Half-dead node (1 target timeout, 1 target OK) MUST trigger recoverNow!
        p.samples = [
            (28, 0, nil),
            (28, 28, nil), (28, 28, nil),
            (28, 28, nil), (28, 28, nil),
            (28, 28, nil), (28, 28, nil),
        ]
        let recHalf = e.recoverNow(maxAttempts: 3)
        precondition(!recHalf.ok && ax.clicks == ["A", "B", "C"], "Expected A,B,C tried, got \(ax.clicks)")
        let afterHalf = try state()
        for dead in ["A", "B", "C"] {
            precondition((afterHalf.nodes[dead]?.blacklisted_until ?? 0) > Date().timeIntervalSince1970 + 800,
                "Dead node \(dead) must be quarantined even when exit IP is nil")
        }

        p.step = "3"
        // 3. Control failure (AX denied) must NEVER quarantine the target!
        ax.denyTarget = "D"
        p.samples = [(28, 28, nil)]
        let ctrlFail = e.switchSingle(target: "D")
        let stAfterDeny = try state()
        precondition(!ctrlFail.ok && stAfterDeny.nodes["D"]?.blacklisted_until == 0)
        ax.denyTarget = nil

        p.step = "4"
        // 4. Single-target timeout while the other target is healthy (<2500ms) must NOT trigger auto-recovery!
        ax.clicks.removeAll()
        precondition(e.handleAutoControl(subcommand: "on").0)
        p.samples = [(28, 0, nil), (28, 0, nil), (28, 0, nil), (28, 0, nil)]
        for _ in 0..<4 { e.runMonitorTick() }
        precondition(ax.clicks.isEmpty, "Single-target timeout with healthy surviving target must NOT auto-switch")

        // 4b. Auto-recovery triggers on 3 consecutive dual-timeout rounds (skipping quarantined A/B/C -> picks D!)
        p.samples = [(28, 28, nil), (28, 28, nil), (28, 28, nil), (0, 0, "fp-D")]
        for _ in 0..<3 { e.runMonitorTick() }
        precondition(ax.clicks == ["D"], "Expected auto-recovery on 3 dual-timeout rounds to skip A/B/C and switch to D, got \(ax.clicks)")
        precondition(e.statusSnapshot().cooldown_remaining_sec > 590, "Expected 10-minute post-recovery cooldown")

        p.step = "5"
        // 5. Clear quarantine, verify 1 or 2 dual-timeouts do NOT switch yet, cert error resets streak!
        _ = e.handleAutoControl(subcommand: "clear-quarantine")
        let e2 = engine()
        ax.clicks.removeAll()
        p.samples = [(28, 28, nil), (28, 28, nil)]
        e2.runMonitorTick(); e2.runMonitorTick()
        precondition(e2.statusSnapshot().consecutive_round_failures == 2 && ax.clicks.isEmpty)
        // Cert error resets consecutive timeout streak!
        p.samples = [(60, 60, nil)]
        e2.runMonitorTick()
        precondition(e2.statusSnapshot().consecutive_round_failures == 0 && ax.clicks.isEmpty)

        p.step = "6"
        // 6. Self-heal without exit change must NOT credit success or quarantine!
        let attemptsABefore = e2.rankedFavorites(includeQuarantined: true).first { $0.name == "A" }?.recovery_attempts ?? 0
        p.samples = [(0, 0, "same"), (0, 0, "same")]
        precondition(e2.switchSingle(target: "A").action == "switch_self_healed")
        let rowsAfterSelfHeal = e2.rankedFavorites(includeQuarantined: true)
        precondition(rowsAfterSelfHeal.first { $0.name == "A" }?.recovery_attempts == attemptsABefore)
        precondition(rowsAfterSelfHeal.first { $0.name == "A" }?.quarantined_remaining_sec == 0)

        p.step = "7"
        // 7. Confirmed switch credits success; confirmed timeout quarantines!
        p.samples = [(0, 0, "old"), (0, 0, "new"), (0, 0, "old2"), (28, 28, "bad1"), (28, 28, "bad2")]
        precondition(e2.switchSingle(target: "B").action == "switch_verified")
        precondition(!e2.switchSingle(target: "C").ok)
        let rows = e2.rankedFavorites(includeQuarantined: true)
        precondition(rows.first?.name == "B" && rows.last?.name == "C" && rows.last!.quarantined_remaining_sec > 890)

        p.step = "8"
        // 8. Cancellation stops scan immediately and does NOT return-trip!
        ax.beforePress = { e2.cancelCurrentTask() }
        let countBefore = ax.clicks.count
        p.samples = [(0, 0, "old")]
        precondition(!e2.scanFavorites(limit: 2, returnTo: "B").ok && ax.clicks.count == countBefore)
        ax.beforePress = nil

        p.step = "9"
        // 9. Scan survives a single inconsistent/policy node (B) and continues to confirm the next favorite (D)!
        _ = e2.handleAutoControl(subcommand: "clear-quarantine")
        p.samples = [(0, 0, "init"), (60, 0, "init"), (0, 0, "s2")]
        let scanRes = e2.scanFavorites(limit: 2, returnTo: nil)
        precondition(scanRes.tested.count == 2 && scanRes.ok && scanRes.tested[1].ok, "Scan should continue past single policy error and verify next node: \(scanRes)")

        // 10. Event log allowlist & 0600 permissions
        precondition(p.samples.isEmpty)
        let events = e2.readRecentEvents(limit: 100)
        precondition(!events.isEmpty && events.allSatisfy { Set($0.keys) == ["timestamp", "event_type"] })
        for file in [e2.stateFileURL, e2.eventsFileURL] {
            let attrs = try FileManager.default.attributesOfItem(atPath: file.path)
            precondition(attrs[.posixPermissions] as? Int == 0o600)
        }
        print("Swift safety, half-dead recovery, quarantine, wave progression, scan resilience and cancel passed")
    }
}
