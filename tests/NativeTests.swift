func check(_ cond: Bool, line: Int = #line, _ msg: @autoclosure () -> String = "") {
    if !cond {
        fputs("FAIL L\(line): \(msg())\n", stderr)
        exit(1)
    }
}
import Foundation

final class FakeAX: AstrillAXController {
    var clicks = [String]()
    var regionalClicks = [(String, String)]()
    var beforePress: (() -> Void)?
    var denyTarget: String? = nil
    var regionalList: [LiveServerEntry] = []
    override func fetchLiveFavorites() -> Result<LiveFavoritesInfo, AXControlError> {
        .success(LiveFavoritesInfo(
            favorites: ["A", "B", "C", "D"],
            regionalEntries: regionalList,
            uniqueRegionalNames: regionalList.count,
            enabledPressEntries: 4
        ))
    }
    override func previewFavorite(_ name: String) -> Result<String, AXControlError> { .success(name) }
    override func previewServer(_ name: String, group: String) -> Result<String, AXControlError> { .success("\(group) / \(name)") }
    override func pressFavorite(_ name: String, authorize: () -> Bool) -> Result<Void, AXControlError> {
        beforePress?()
        guard authorize() else { return .failure(.operationStopped) }
        if name == denyTarget { return .failure(.permissionDenied) }
        clicks.append(name)
        return .success(())
    }
    override func pressServer(_ name: String, group: String, authorize: () -> Bool) -> Result<Void, AXControlError> {
        beforePress?()
        guard authorize() else { return .failure(.operationStopped) }
        if name == denyTarget { return .failure(.permissionDenied) }
        clicks.append(name)
        regionalClicks.append((group, name))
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
        check(!samples.isEmpty, "FakeProber ran out of samples at step=\(step) remaining_calls")
        let (rc1, rc2, fp) = samples.removeFirst()
        func make(_ alias: String, _ rc: Int32) -> TargetProbeInfo {
            let target = classify(rc: rc, meta: ["http_connect": "200", "http_code": rc == 0 ? "204" : "000"],
                stderr: "", viaProxy: true, alias: alias, host: "example.org", expectedCode: 204, expectedContains: "", body: "")
            if rc == 60 { check(target.error_kind == "tls_cert_error") }
            if rc == 56 { check(target.error_kind == "dns_or_network") }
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
        check(legacyEngine.statusSnapshot().auto_enabled == true)

        let ax = FakeAX(), p = FakeProber()
        func engine() -> CoreEngine { CoreEngine(runtimeDir: root, ax: ax, prober: p, settle: {}) }
        let e = engine()
        func state() throws -> PersistedState {
            try JSONDecoder().decode(PersistedState.self, from: Data(contentsOf: e.stateFileURL))
        }
        check(!p.detectRuntime().path_ambiguous)
        check(p.parseRuntime(p.system + "\nHTTPSEnable : 1\nHTTPSProxy : 127.0.0.1\nHTTPSPort : 1234", p.proc).path_ambiguous)
        check(p.parseRuntime("", p.proc).path_ambiguous)

        p.step = "1"
        // 1. Cert error (60) and network reset (56) must NEVER trigger recoverNow!
        p.samples = [(60, 60, nil), (56, 56, nil)]
        check(!e.recoverNow().ok && !e.recoverNow().ok && ax.clicks.isEmpty)

        p.step = "2"
        // 2. Half-dead node (1 target timeout, 1 target OK) MUST trigger recoverNow!
        p.samples = [
            (28, 0, nil),
            (28, 28, nil), (28, 28, nil),
            (28, 28, nil), (28, 28, nil),
            (28, 28, nil), (28, 28, nil),
        ]
        let recHalf = e.recoverNow(maxAttempts: 3)
        check(!recHalf.ok && ax.clicks == ["A", "B", "C"], "Expected A,B,C tried, got \(ax.clicks)")
        let afterHalf = try state()
        for dead in ["A", "B", "C"] {
            check((afterHalf.nodes[dead]?.blacklisted_until ?? 0) > Date().timeIntervalSince1970 + 800,
                "Dead node \(dead) must be quarantined even when exit IP is nil")
        }

        p.step = "3"
        // 3. Control failure (AX denied) must NEVER quarantine the target!
        ax.denyTarget = "D"
        p.samples = [(28, 28, nil)]
        let ctrlFail = e.switchSingle(target: "D")
        let stAfterDeny = try state()
        check(!ctrlFail.ok && stAfterDeny.nodes["D"]?.blacklisted_until == 0)
        ax.denyTarget = nil

        p.step = "4"
        // 4. Single-target timeout while the other target is healthy (<2500ms) must NOT trigger auto-recovery!
        ax.clicks.removeAll()
        check(e.handleAutoControl(subcommand: "on").0)
        p.samples = [(28, 0, nil), (28, 0, nil), (28, 0, nil), (28, 0, nil)]
        for _ in 0..<4 { e.runMonitorTick() }
        check(ax.clicks.isEmpty, "Single-target timeout with healthy surviving target must NOT auto-switch")

        // 4b. Auto-recovery triggers on 3 consecutive dual-timeout rounds (skipping quarantined A/B/C -> picks D!)
        p.samples = [(28, 28, nil), (28, 28, nil), (28, 28, nil), (0, 0, "fp-D")]
        for _ in 0..<3 { e.runMonitorTick() }
        check(ax.clicks == ["D"], "Expected auto-recovery on 3 dual-timeout rounds to skip A/B/C and switch to D, got \(ax.clicks)")
        check(e.statusSnapshot().cooldown_remaining_sec > 590, "Expected 10-minute post-recovery cooldown")

        p.step = "5"
        // 5. Clear quarantine, verify 1 or 2 dual-timeouts do NOT switch yet, cert error resets streak!
        _ = e.handleAutoControl(subcommand: "clear-quarantine")
        let e2 = engine()
        ax.clicks.removeAll()
        p.samples = [(28, 28, nil), (28, 28, nil)]
        e2.runMonitorTick(); e2.runMonitorTick()
        check(e2.statusSnapshot().consecutive_round_failures == 2 && ax.clicks.isEmpty)
        // Cert error resets consecutive timeout streak!
        p.samples = [(60, 60, nil)]
        e2.runMonitorTick()
        check(e2.statusSnapshot().consecutive_round_failures == 0 && ax.clicks.isEmpty)

        p.step = "6"
        // 6. Self-heal without exit change must NOT credit success or quarantine!
        let attemptsABefore = e2.rankedFavorites(includeQuarantined: true).first { $0.name == "A" }?.recovery_attempts ?? 0
        p.samples = [(0, 0, "same"), (0, 0, "same")]
        check(e2.switchSingle(target: "A").action == "switch_self_healed")
        let rowsAfterSelfHeal = e2.rankedFavorites(includeQuarantined: true)
        check(rowsAfterSelfHeal.first { $0.name == "A" }?.recovery_attempts == attemptsABefore)
        check(rowsAfterSelfHeal.first { $0.name == "A" }?.quarantined_remaining_sec == 0)

        p.step = "7"
        // 7. Confirmed switch credits success; confirmed timeout quarantines!
        p.samples = [(0, 0, "old"), (0, 0, "new"), (0, 0, "old2"), (28, 28, "bad1"), (28, 28, "bad2")]
        check(e2.switchSingle(target: "B").action == "switch_verified")
        check(!e2.switchSingle(target: "C").ok)
        let rows = e2.rankedFavorites(includeQuarantined: true)
        check(rows.first?.name == "B" && rows.last?.name == "C" && rows.last!.quarantined_remaining_sec > 890)

        p.step = "8"
        // 8. Cancellation stops scan immediately and does NOT return-trip!
        ax.beforePress = { e2.cancelCurrentTask() }
        let countBefore = ax.clicks.count
        p.samples = [(0, 0, "old")]
        check(!e2.scanFavorites(limit: 2, returnTo: "B").ok && ax.clicks.count == countBefore)
        ax.beforePress = nil

        p.step = "9"
        // 9. Scan survives a single inconsistent/policy node (B) and continues to confirm the next favorite (D)!
        _ = e2.handleAutoControl(subcommand: "clear-quarantine")
        p.samples = [(0, 0, "init"), (60, 0, "init"), (0, 0, "s2")]
        let scanRes = e2.scanFavorites(limit: 2, returnTo: nil)
        check(scanRes.tested.count == 2 && scanRes.ok && scanRes.tested[1].ok, "Scan should continue past single policy error and verify next node: \(scanRes)")

        // 10. Regional priority fallback + full escalation (Favorites -> Curated Regional -> Auto-Reset Quarantine & Restart)
        p.step = "10"
        let escDir = root.appendingPathComponent("escalation")
        try FileManager.default.createDirectory(at: escDir, withIntermediateDirectories: true)
        let fakeNow = ISO8601DateFormatter().date(from: "2026-12-30T09:05:00Z")!
        let escAX = FakeAX()
        escAX.regionalList = [
            LiveServerEntry(name: "Africa Node", group: "Africa"),
            LiveServerEntry(name: "Hong Kong for China 1", group: "Asia"),
            LiveServerEntry(name: "[China] Supercharged 1", group: "Americas"),
        ]
        let escProber = FakeProber()
        escProber.samples = [(0, 0, "init")]
        let currentFakeNow = fakeNow
        let escEngine = CoreEngine(runtimeDir: escDir, ax: escAX, prober: escProber, settle: {}, nowProvider: { currentFakeNow })
        _ = escEngine.handleAutoControl(subcommand: "on")
        // Pre-quarantine all 4 favorites so next auto-recovery must escalate directly to curated regional fallback!
        let stURL = escEngine.stateFileURL
        var stRaw = try JSONDecoder().decode(PersistedState.self, from: Data(contentsOf: stURL))
        let futureBL = currentFakeNow.timeIntervalSince1970 + 1800
        for n in ["A", "B", "C", "D"] {
            stRaw.nodes[n] = NodeHealthRecord(name: n, favorite_order: 0, blacklisted_until: futureBL)
        }
        try JSONEncoder().encode(stRaw).write(to: stURL)
        let escEngine2 = CoreEngine(runtimeDir: escDir, ax: escAX, prober: escProber, settle: {}, nowProvider: { currentFakeNow })
        // 3 dual-timeout monitor ticks -> triggers regional fallback wave -> tries Hong Kong for China 1 & [China] Supercharged 1 (NOT Africa!)
        escProber.samples = [
            (28, 28, nil), (28, 28, nil), (28, 28, nil),
            (28, 28, nil), (28, 28, nil),
            (28, 28, nil), (28, 28, nil),
        ]
        for _ in 0..<3 { escEngine2.runMonitorTick() }
        check(escAX.regionalClicks.count == 2, "Expected 2 curated regional clicks, got \(escAX.regionalClicks)")
        check(escAX.regionalClicks.allSatisfy { $0.0 != "Africa" })
        check(escEngine2.statusSnapshot().fallback_stage == 1)
        // Now BOTH favorites (A..D) AND regional pool are quarantined AND wave cooldown (600s) just set -> wait 601s -> Stage 2 auto-resets quarantine & restarts from favorites!
        escAX.clicks.removeAll()
        escAX.regionalClicks.removeAll()
        // Re-quarantine both regional nodes and expire wave cooldown so Stage 2 triggers cleanly
        var st2 = try JSONDecoder().decode(PersistedState.self, from: Data(contentsOf: stURL))
        let nowSec = currentFakeNow.timeIntervalSince1970
        for n in ["Hong Kong for China 1", "[China] Supercharged 1"] {
            st2.nodes[n] = NodeHealthRecord(name: n, favorite_order: 9999, blacklisted_until: nowSec + 1800)
        }
        st2.wave_cooldown_until = 0
        st2.last_switch_at = 0
        try JSONEncoder().encode(st2).write(to: stURL)
        let escEngine3 = CoreEngine(runtimeDir: escDir, ax: escAX, prober: escProber, settle: {}, nowProvider: { currentFakeNow })
        escProber.samples = [
            (28, 28, nil), (28, 28, nil), (28, 28, nil),
            (0, 0, "fp-fresh-A"),
        ]
        for _ in 0..<3 { escEngine3.runMonitorTick() }
        check(escAX.clicks == ["A"] || escAX.clicks == ["B"], "Expected Stage 2 auto-reset to restart from favorites, got \(escAX.clicks)")

        // 11. discoverWorkingNodes searches regional servers, selects fastest working node, and updates curated pool!
        p.step = "11"
        let discDir = root.appendingPathComponent("discover")
        try FileManager.default.createDirectory(at: discDir, withIntermediateDirectories: true)
        let discAX = FakeAX()
        discAX.regionalList = [
            LiveServerEntry(name: "Hong Kong for China 1", group: "Asia"),
            LiveServerEntry(name: "Japan China Supercharged 1", group: "Asia"),
        ]
        let discProber = FakeProber()
        discProber.samples = [
            (0, 0, "init"),              // initial probe
            (28, 28, nil), (28, 28, nil), // fav 1 dead
            (28, 28, nil), (28, 28, nil), // fav 2 dead
            (0, 0, "fp-hk"),             // HK working
            (0, 0, "fp-jp"),             // JP working
            (0, 0, "fp-hk-best"),        // switch back to fastest working node
        ]
        let discEngine = CoreEngine(runtimeDir: discDir, ax: discAX, prober: discProber, settle: {}, nowProvider: { currentFakeNow })
        let discRes = discEngine.discoverWorkingNodes(limit: 4, regionalOnly: false, dryRun: false)
        check(discRes.ok && !discRes.outside_favorites.isEmpty, "Expected discover to find regional working nodes: \(discRes)")
        let schedSt = discEngine.handleScheduleControl(subcommand: "status").2
        check(schedSt.curated_count >= 2)

        // 12. Nightly schedule guard: NEVER catches up at 09:00; runs ONCE at configured hour (03:00); never repeats same day!
        p.step = "12"
        let nightDir = root.appendingPathComponent("nightly")
        try FileManager.default.createDirectory(at: nightDir, withIntermediateDirectories: true)
        let nightAX = FakeAX()
        nightAX.regionalList = [LiveServerEntry(name: "Hong Kong for China 1", group: "Asia")]
        let nightProber = FakeProber()
        nightProber.step = "12"
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone.current
        var morningDate = cal.date(bySettingHour: 9, minute: 10, second: 0, of: Date())!
        let nightEngine = CoreEngine(runtimeDir: nightDir, ax: nightAX, prober: nightProber, settle: {}, nowProvider: { morningDate })
        let (schOnOK, _, _) = nightEngine.handleScheduleControl(subcommand: "on", hour: 3)
        check(schOnOK)
        // Morning tick at 09:10 must NOT trigger nightly scan!
        nightProber.samples = [(0, 0, "morn")]
        nightEngine.runMonitorTick()
        check(nightAX.clicks.isEmpty, "Nightly scan must NEVER catch up during morning hours!")
        // Switch clock to 03:05 -> MUST run full curation ONCE and record curated_nodes!
        morningDate = cal.date(bySettingHour: 3, minute: 5, second: 0, of: Date())!
        nightProber.samples = [
            (0, 0, "n0"), // monitor tick
            (0, 0, "n1"), // curate initial probe
            (0, 0, "n2"), // A ok
            (0, 0, "n3"), // B ok
            (0, 0, "n4"), // C ok
            (0, 0, "n5"), // D ok
            (0, 0, "n6"), // HK ok
            (0, 0, "n7"), // switch to best
        ]
        nightEngine.runMonitorTick()
        let afterNight = nightEngine.handleScheduleControl(subcommand: "status").2
        check(!afterNight.last_run_day.isEmpty && afterNight.curated_count >= 4 && !afterNight.last_summary.isEmpty,
            "Expected nightly curation to populate curated pool and summary: \(afterNight)")
        // Second tick same night at 03:10 must NOT run again!
        let clicksAfterFirst = nightAX.clicks.count
        morningDate = cal.date(bySettingHour: 3, minute: 10, second: 0, of: Date())!
        nightProber.samples = [(0, 0, "n8")]
        nightEngine.runMonitorTick()
        check(nightAX.clicks.count == clicksAfterFirst, "Nightly curation must run at most once per day")

        // 13. Event log allowlist & 0600 permissions
        check(p.samples.isEmpty)
        let events = e2.readRecentEvents(limit: 100)
        check(!events.isEmpty && events.allSatisfy { Set($0.keys) == ["timestamp", "event_type"] })
        for file in [e2.stateFileURL, e2.eventsFileURL] {
            let attrs = try FileManager.default.attributesOfItem(atPath: file.path)
            check(attrs[.posixPermissions] as? Int == 0o600)
        }
        print("Swift safety, escalation, regional fallback, discover, nightly curation and permissions passed")
    }
}
