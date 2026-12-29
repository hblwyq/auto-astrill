import Foundation

final class FakeAX: AstrillAXController {
    var clicks = [String]()
    var beforePress: (() -> Void)?
    override func fetchLiveFavorites() -> Result<LiveFavoritesInfo, AXControlError> {
        .success(LiveFavoritesInfo(favorites: ["A", "B", "C", "D"], uniqueRegionalNames: 4, enabledPressEntries: 4))
    }
    override func previewFavorite(_ name: String) -> Result<String, AXControlError> { .success(name) }
    override func pressFavorite(_ name: String, authorize: () -> Bool) -> Result<Void, AXControlError> {
        beforePress?()
        guard authorize() else { return .failure(.operationStopped) }
        clicks.append(name)
        return .success(())
    }
}

final class FakeProber: RuntimeProber {
    let system = "HTTPEnable : 1\nHTTPPort : 3213\nHTTPProxy : 127.0.0.1"
    let proc = "123 /Applications/Astrill.app/Contents/MacOS/openweb --proxy-port 3213"
    var samples: [(Int32, String?)] = []
    override func detectRuntime() -> RuntimeInfo { parseRuntime(system, proc) }
    override func runProbeRound(runtime: RuntimeInfo, preExitFingerprint: String?, timeoutOverride: Double?, checkTrace: Bool) -> (ProbeRoundInfo, String?) {
        let (rc, fp) = samples.removeFirst()
        let target = classify(rc: rc, meta: ["http_connect": "200", "http_code": rc == 0 ? "204" : "000"],
            stderr: "", viaProxy: true, alias: "fake", host: "example.org", expectedCode: 204, expectedContains: "", body: "")
        if rc == 60 { precondition(target.error_kind == "tls_cert_error") }
        if rc == 56 { precondition(target.error_kind == "dns_or_network") }
        return (ProbeRoundInfo(mode: "openweb", proxy_port: 3213, path_ambiguous: false, local_control: "ok",
            targets: [target, target], all_targets_ok: target.ok, all_targets_timed_out: target.error_kind == "tls_handshake_timeout",
            round_incomplete: false, elapsed_ms: 1, exit_changed_since_prev: false, timestamp: 1), fp)
    }
}

@main struct NativeTests {
    static func main() throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1])
        let ax = FakeAX(), p = FakeProber()
        func engine() -> CoreEngine { CoreEngine(runtimeDir: root, ax: ax, prober: p, settle: {}) }
        let e = engine()
        func state() throws -> PersistedState {
            try JSONDecoder().decode(PersistedState.self, from: Data(contentsOf: e.stateFileURL))
        }
        precondition(!p.detectRuntime().path_ambiguous)
        precondition(p.parseRuntime(p.system + "\nHTTPSEnable : 1\nHTTPSProxy : 127.0.0.1\nHTTPSPort : 1234", p.proc).path_ambiguous)
        precondition(p.parseRuntime("", p.proc).path_ambiguous)
        p.samples = [(60,nil), (56,nil), (28,nil), (28,nil), (60,nil), (28,nil)]
        precondition(!e.recoverNow().ok && !e.recoverNow().ok)
        precondition(e.handleAutoControl(subcommand: "on").0)
        for _ in 0..<4 { e.runMonitorTick() }
        precondition(e.statusSnapshot().consecutive_round_failures == 1 && ax.clicks.isEmpty)
        p.samples = [(28,nil), (28,nil)] + Array(repeating: (28,nil), count: 6)
        ax.beforePress = { precondition(e.switchSingle(target: "D").action == "busy") }
        e.runMonitorTick(); e.runMonitorTick()
        let exhausted = try state()
        precondition(exhausted.incident?.attempts_used == 3 && ax.clicks == ["A", "B", "C"])
        precondition(exhausted.nodes["A"]?.blacklisted_until == 0)
        let next = engine()
        ax.beforePress = nil
        p.samples = [(28,nil), (28,nil), (28,nil), (0,"old")]
        for _ in 0..<4 { next.runMonitorTick() }
        let healed = try state()
        precondition(ax.clicks.count == 3 && healed.incident == nil && next.statusSnapshot().cooldown_remaining_sec > 0)
        ax.beforePress = { next.cancelCurrentTask() }
        p.samples = [(0,"old")]
        precondition(!next.scanFavorites(limit: 2, returnTo: "C").ok && ax.clicks.count == 3)
        ax.beforePress = nil
        p.samples = [(0,"old"), (0,"old"), (0,"old"), (0,"new"), (0,"new"), (28,"bad"), (28,"bad")]
        precondition(next.switchSingle(target: "A").action == "switch_self_healed")
        precondition(next.switchSingle(target: "B").action == "switch_verified")
        precondition(!next.switchSingle(target: "C").ok)
        let rows = next.rankedFavorites(includeQuarantined: true)
        precondition(rows.first?.name == "B" && rows.last?.name == "C" && rows.last!.quarantined_remaining_sec > 890)
        precondition(rows.first { $0.name == "A" }?.recovery_attempts == 0)
        precondition(p.samples.isEmpty)
        let events = next.readRecentEvents(limit: 100)
        precondition(!events.isEmpty && events.allSatisfy { Set($0.keys) == ["timestamp", "event_type"] })
        for file in [next.stateFileURL, next.eventsFileURL] {
            let attrs = try FileManager.default.attributesOfItem(atPath: file.path)
            precondition(attrs[.posixPermissions] as? Int == 0o600)
        }
        print("Swift safety, restart, cancellation, ranking and quarantine passed")
    }
}
