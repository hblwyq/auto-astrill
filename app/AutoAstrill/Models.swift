import Foundation

struct SwitchRecoverySample: Codable {
    var timestamp: Double
    var incident_id: String
    var confirmed_node_changed: Bool
    var dual_verify_ok: Bool
    var recovery_ms: Double?
    var error_kind: String
}

struct IncidentState: Codable {
    var incident_id: String
    var started_at: Double
    var attempts_used: Int
    var max_attempts: Int
    var budget_sec: Double
    var tried_nodes: [String]
    var last_error: String

    func budgetRemaining(now: Double) -> Double {
        guard now >= started_at else { return 0 }
        return max(0, budget_sec - (now - started_at))
    }

    func canAttempt(now: Double) -> Bool {
        attempts_used < max_attempts && budgetRemaining(now: now) > 0.0
    }
}

struct NodeHealthRecord: Codable {
    var name: String
    var favorite_order: Int
    var total_probes: Int = 0
    var success_probes: Int = 0
    var recent_results: [Bool] = []
    var consecutive_failures: Int = 0
    var consecutive_confirmed_switch_failures: Int = 0
    var incident_count: Int = 0
    var ewma_rtt_ms: Double? = nil
    var last_rtt_ms: Double? = nil
    var last_ok_at: Double? = nil
    var last_fail_at: Double? = nil
    var last_switch_at: Double? = nil
    var blacklisted_until: Double = 0.0
    var last_error_kind: String = ""
    var recovery_samples: [SwitchRecoverySample] = []

    mutating func prune(now: Double, windowSec: Double = 7 * 86400.0) {
        let cutoff = now - windowSec
        recovery_samples = recovery_samples.filter { $0.timestamp >= cutoff }
    }
}

struct LiveServerEntry: Codable, Equatable {
    var name: String
    var group: String
}

struct CuratedNodeRecord: Codable, Equatable {
    var name: String
    var group: String
    var rtt_ms: Double
    var verified_at: Double
}

struct PersistedState: Codable {
    var schema_version: Int = 2
    var current_node: String? = nil
    var last_switch_at: Double = 0.0
    var wave_cooldown_until: Double = 0.0
    var consecutive_round_failures: Int = 0
    var consecutive_degraded_rounds: Int = 0
    var consecutive_severe_slow_rounds: Int = 0
    var fallback_stage: Int = 0
    var incident: IncidentState? = nil
    var nodes: [String: NodeHealthRecord] = [:]
    var curated_nodes: [CuratedNodeRecord] = []
    var auto_enabled: Bool = false
    var paused_until: Double = 0.0
    var nightly_scan_enabled: Bool = false
    var nightly_scan_hour: Int = 3
    var last_nightly_scan_day: String = ""
    var last_nightly_summary: String = ""
    var watched_site_url: String = ""

    init() {}

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        schema_version = (try? c.decodeIfPresent(Int.self, forKey: .schema_version)) ?? 2
        current_node = try? c.decodeIfPresent(String.self, forKey: .current_node)
        last_switch_at = (try? c.decodeIfPresent(Double.self, forKey: .last_switch_at)) ?? 0.0
        wave_cooldown_until = (try? c.decodeIfPresent(Double.self, forKey: .wave_cooldown_until)) ?? 0.0
        consecutive_round_failures = (try? c.decodeIfPresent(Int.self, forKey: .consecutive_round_failures)) ?? 0
        consecutive_degraded_rounds = (try? c.decodeIfPresent(Int.self, forKey: .consecutive_degraded_rounds)) ?? 0
        consecutive_severe_slow_rounds = (try? c.decodeIfPresent(Int.self, forKey: .consecutive_severe_slow_rounds)) ?? 0
        fallback_stage = (try? c.decodeIfPresent(Int.self, forKey: .fallback_stage)) ?? 0
        incident = try? c.decodeIfPresent(IncidentState.self, forKey: .incident)
        nodes = (try? c.decodeIfPresent([String: NodeHealthRecord].self, forKey: .nodes)) ?? [:]
        curated_nodes = (try? c.decodeIfPresent([CuratedNodeRecord].self, forKey: .curated_nodes)) ?? []
        auto_enabled = (try? c.decodeIfPresent(Bool.self, forKey: .auto_enabled)) ?? false
        paused_until = (try? c.decodeIfPresent(Double.self, forKey: .paused_until)) ?? 0.0
        nightly_scan_enabled = (try? c.decodeIfPresent(Bool.self, forKey: .nightly_scan_enabled)) ?? false
        nightly_scan_hour = (try? c.decodeIfPresent(Int.self, forKey: .nightly_scan_hour)) ?? 3
        last_nightly_scan_day = (try? c.decodeIfPresent(String.self, forKey: .last_nightly_scan_day)) ?? ""
        last_nightly_summary = (try? c.decodeIfPresent(String.self, forKey: .last_nightly_summary)) ?? ""
        watched_site_url = (try? c.decodeIfPresent(String.self, forKey: .watched_site_url)) ?? ""
    }
}

struct RuntimeInfo: Codable {
    var astrill_running: Bool
    var openweb_running: Bool
    var openweb_ports: [Int]
    var openvpn_running: Bool
    var wireguard_running: Bool
    var system_proxy_enabled: Bool
    var system_proxy_host: String?
    var system_proxy_port: Int?
    var port_drift_detected: Bool
    var path_ambiguous: Bool
    var effective_proxy_port: Int?
    var mode: String
    var notes: [String]
}

struct TargetProbeInfo: Codable {
    var alias: String
    var url_host: String
    var ok: Bool
    var expected_code: Int
    var http_connect_code: Int
    var http_code: Int
    var connect_ms: Double
    var tls_ms: Double
    var ttfb_ms: Double
    var total_ms: Double
    var curl_exit_code: Int
    var error_kind: String
    var error_detail: String
}

struct ProbeRoundInfo: Codable {
    var mode: String
    var proxy_port: Int?
    var path_ambiguous: Bool
    var local_control: String
    var targets: [TargetProbeInfo]
    var all_targets_ok: Bool
    var all_targets_timed_out: Bool
    var round_incomplete: Bool
    var elapsed_ms: Double
    var exit_changed_since_prev: Bool
    var timestamp: Double

    var primaryRttMs: Double? {
        let oks = targets.filter { $0.ok }.map(\.total_ms)
        return oks.max()
    }
}

struct FavoriteRankingRow: Codable {
    var name: String
    var tier: Int
    var smooth_recovery_rate: Double
    var recovery_successes: Int
    var recovery_attempts: Int
    var median_recovery_ms: Double?
    var last_success_at: Double?
    var online_success_rate: Double
    var ewma_rtt_ms: Double?
    var quarantined_remaining_sec: Double
    var favorite_order: Int
    var group: String? = nil
}

struct AttemptSummary: Codable {
    var to_node: String
    var control_succeeded: Bool
    var dual_verify_ok: Bool
    var exit_changed: Bool?
    var recovery_ms: Double?
    var detail: String
}

struct SwitchAPIResult: Codable {
    var ok: Bool
    var action: String
    var message: String
    var attempts: [AttemptSummary]?
}

struct ScanItem: Codable {
    var name: String
    var ok: Bool
    var rtt_ms: Double?
    var recovery_ms: Double?
    var detail: String
    var group: String? = nil
}

struct ScanAPIResult: Codable {
    var message: String? = nil
    var ok: Bool
    var tested: [ScanItem]
    var returned_to: String?
    var returned_ok: Bool?
}

struct DiscoverAPIResult: Codable {
    var ok: Bool
    var message: String
    var tested_count: Int
    var working: [ScanItem]
    var selected_node: String?
    var selected_rtt_ms: Double?
    var outside_favorites: [String]
}

struct CurateAPIResult: Codable {
    var ok: Bool
    var message: String
    var tested_count: Int
    var working_count: Int
    var top_nodes: [CuratedNodeRecord]
    var selected_node: String?
    var outside_favorites: [String]
}

struct ScheduleStatus: Codable {
    var enabled: Bool
    var hour: Int
    var last_run_day: String
    var last_summary: String
    var curated_count: Int
    var curated_nodes: [CuratedNodeRecord]
}

struct StatusSnapshot: Codable {
    var pid: Int32
    var ax_trusted: Bool
    var auto_enabled: Bool
    var paused_remaining_sec: Double
    var mode: String
    var proxy_port: Int?
    var path_ambiguous: Bool
    var last_known_favorite: String?
    var last_round: ProbeRoundInfo?
    var favorites_count: Int
    var quarantined_count: Int
    var cooldown_remaining_sec: Double
    var consecutive_round_failures: Int
    var busy_task: String?
    var last_status_line: String
    var login_item_enabled: Bool
    var nightly_scan_enabled: Bool
    var nightly_scan_hour: Int
    var last_nightly_summary: String
    var curated_count: Int
    var fallback_stage: Int
}

struct IPCRequest: Codable {
    var action: String
    var params: [String: AnyCodable]?
}

struct IPCResponse: Codable {
    var ok: Bool
    var data: AnyCodable?
    var error: String?
    var message: String?
}

/// Minimal JSON value wrapper for arbitrary IPC params & responses.
enum AnyCodable: Codable {
    case null
    case bool(Bool)
    case int(Int)
    case double(Double)
    case string(String)
    case array([AnyCodable])
    case object([String: AnyCodable])

    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null; return }
        if let b = try? c.decode(Bool.self) { self = .bool(b); return }
        if let i = try? c.decode(Int.self) { self = .int(i); return }
        if let d = try? c.decode(Double.self) { self = .double(d); return }
        if let s = try? c.decode(String.self) { self = .string(s); return }
        if let a = try? c.decode([AnyCodable].self) { self = .array(a); return }
        if let o = try? c.decode([String: AnyCodable].self) { self = .object(o); return }
        self = .null
    }

    func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .null: try c.encodeNil()
        case .bool(let v): try c.encode(v)
        case .int(let v): try c.encode(v)
        case .double(let v): try c.encode(v)
        case .string(let v): try c.encode(v)
        case .array(let v): try c.encode(v)
        case .object(let v): try c.encode(v)
        }
    }

    var stringValue: String? {
        if case .string(let s) = self { return s }
        return nil
    }

    var boolValue: Bool? {
        if case .bool(let b) = self { return b }
        return nil
    }

    var intValue: Int? {
        switch self {
        case .int(let i): return i
        case .double(let d): return Int(exactly: d)
        default: return nil
        }
    }

    var doubleValue: Double? {
        switch self {
        case .double(let d): return d
        case .int(let i): return Double(i)
        default: return nil
        }
    }

    static func fromEncodable<T: Encodable>(_ value: T) -> AnyCodable {
        guard let data = try? JSONEncoder().encode(value),
              let decoded = try? JSONDecoder().decode(AnyCodable.self, from: data) else {
            return .null
        }
        return decoded
    }
}
