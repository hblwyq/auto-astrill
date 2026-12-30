import Foundation

class RuntimeProber {
    private let targetURLs: [(alias: String, url: String, host: String, code: Int)] = [
        ("google-204", "https://www.google.com/generate_204", "www.google.com", 204),
        ("cloudflare-204", "https://cp.cloudflare.com/generate_204", "cp.cloudflare.com", 204),
    ]
    private let traceURL = "https://www.cloudflare.com/cdn-cgi/trace"
    private let localControlURL = "http://captive.apple.com/hotspot-detect.html"
    private let localControlMarker = "<TITLE>Success</TITLE>"

    private let timeoutErrorKinds: Set<String> = [
        "tls_handshake_timeout", "ttfb_timeout", "connect_timeout", "timeout"
    ]
    private let nonSwitchableKinds: Set<String> = [
        "tls_cert_error", "captive_or_redirect", "http_rate_or_auth"
    ]

    func monotonicNow() -> Double {
        ProcessInfo.processInfo.systemUptime
    }

    func detectRuntime() -> RuntimeInfo {
        let scutilOut = runCmd("/usr/sbin/scutil", ["--proxy"], timeout: 3.0) ?? ""
        let pgrepOut = runCmd("/usr/bin/pgrep", ["-fl", "/Astrill.app/Contents/MacOS/"], timeout: 3.0) ?? ""

        return parseRuntime(scutilOut, pgrepOut)
    }

    func parseRuntime(_ scutilOut: String, _ pgrepOut: String) -> RuntimeInfo {
        var kv: [String: String] = [:]
        for line in scutilOut.split(separator: "\n") {
            let s = String(line)
            if let colon = s.firstIndex(of: ":") {
                let k = s[..<colon].trimmingCharacters(in: .whitespaces)
                let v = s[s.index(after: colon)...].trimmingCharacters(in: .whitespaces)
                kv[k] = v
            }
        }

        let httpEn = (kv["HTTPEnable"] == "1" || kv["HTTPSEnable"] == "1")
        let socksEn = (kv["SOCKSEnable"] == "1")
        let active = ["HTTPS", "HTTP"].filter { kv[$0 + "Enable"] == "1" }
        let scheme = active.first ?? "HTTPS"
        let host = kv[scheme + "Proxy"]
        let port = Int(kv[scheme + "Port"] ?? "")
        let isLoopback = (host == "127.0.0.1" || host == "localhost" || host == "::1")

        var openwebRunning = false
        var openvpnRunning = false
        var wireguardRunning = false
        var astrillCount = 0
        var openwebPortsSet = Set<Int>()

        for line in pgrepOut.split(separator: "\n") {
            let s = String(line)
            if s.hasSuffix("/astrill") || s.contains(" astrill ") { astrillCount += 1 }
            if s.contains("/openweb") || s.contains(" openweb ") {
                openwebRunning = true
                if let range = s.range(of: #"--proxy-port\s+(\d+)"#, options: .regularExpression) {
                    let token = s[range].split(whereSeparator: { $0.isWhitespace })
                    if token.count == 2, let p = Int(token[1]) {
                        openwebPortsSet.insert(p)
                    }
                }
            }
            if s.contains("/asovpnc") || s.contains(" asovpnc ") { openvpnRunning = true }
            if s.contains("/aswgvpnc") || s.contains(" aswgvpnc ") { wireguardRunning = true }
        }

        let openwebPorts = Array(openwebPortsSet).sorted()
        var notes: [String] = []
        var portDrift = false
        var pathAmbiguous = false
        var effectivePort: Int? = nil

        let mode: String
        if openwebRunning {
            mode = "openweb"
            if openwebPorts.count > 1 {
                pathAmbiguous = true
                notes.append("检测到多个 openweb 端口 \(openwebPorts)，暂停自动切换")
            } else if openwebPorts.count == 1 {
                effectivePort = openwebPorts[0]
                if httpEn && isLoopback, let p = port, p != effectivePort {
                    portDrift = true
                    pathAmbiguous = true
                    notes.append("系统代理端口 (\(p)) 与 openweb 实时端口 (\(effectivePort!)) 不一致，暂停自动切换")
                } else if httpEn && !isLoopback {
                    pathAmbiguous = true
                    notes.append("系统代理指向非回环地址，暂停自动切换")
                }

            } else {
                pathAmbiguous = true
                notes.append("openweb 正在运行但未检测到明确代理端口")
            }
            if openvpnRunning || wireguardRunning || active.isEmpty || !(1...65535).contains(effectivePort ?? 0) || active.contains(where: {
                !["localhost", "127.0.0.1", "::1"].contains(kv[$0 + "Proxy"] ?? "") || Int(kv[$0 + "Port"] ?? "") != effectivePort
            }) {
                pathAmbiguous = true
                notes.append("系统代理与 OpenWeb 路径无法唯一对应")
            }
        } else if openvpnRunning || wireguardRunning {
            mode = "tun"
            notes.append("当前为全局隧道模式（\(wireguardRunning ? "WireGuard" : "OpenVPN/StealthVPN")）")
        } else if astrillCount > 0 {
            mode = "disconnected"
            notes.append("Astrill 正在运行但未连接")
        } else {
            mode = "not_running"
            notes.append("Astrill 未运行")
        }

        return RuntimeInfo(
            astrill_running: astrillCount > 0 || openwebRunning || openvpnRunning || wireguardRunning,
            openweb_running: openwebRunning,
            openweb_ports: openwebPorts,
            openvpn_running: openvpnRunning,
            wireguard_running: wireguardRunning,
            system_proxy_enabled: httpEn || socksEn,
            system_proxy_host: host,
            system_proxy_port: port ?? Int(kv["SOCKSPort"] ?? ""),
            port_drift_detected: portDrift,
            path_ambiguous: pathAmbiguous,
            effective_proxy_port: effectivePort,
            mode: mode,
            notes: notes
        )
    }

    func checkLocalControl() -> String {
        guard let routeOut = runCmd("/sbin/route", ["-n", "get", "default"], timeout: 2.0),
              routeOut.contains("interface:") else {
            return "offline_or_captive"
        }
        let (probe, body) = runCurl(
            alias: "local-control",
            url: localControlURL,
            host: "captive.apple.com",
            expectedCode: 200,
            expectedContains: localControlMarker,
            timeoutSec: 3.0,
            proxyURL: nil,
            captureBody: true
        )
        _ = body
        return probe.ok ? "ok" : "offline_or_captive"
    }

    func runProbeRound(
        runtime: RuntimeInfo,
        preExitFingerprint: String?,
        timeoutOverride: Double? = nil,
        checkTrace: Bool = false
    ) -> (ProbeRoundInfo, String?) {
        let m0 = monotonicNow()
        let ts = Date().timeIntervalSince1970

        guard runtime.mode == "openweb", !runtime.path_ambiguous, let port = runtime.effective_proxy_port else {
            let round = ProbeRoundInfo(
                mode: runtime.mode,
                proxy_port: runtime.effective_proxy_port,
                path_ambiguous: runtime.path_ambiguous,
                local_control: "skipped",
                targets: [],
                all_targets_ok: false,
                all_targets_timed_out: false,
                round_incomplete: false,
                elapsed_ms: (monotonicNow() - m0) * 1000.0,
                exit_changed_since_prev: false,
                timestamp: ts
            )
            return (round, nil)
        }

        let localStatus = checkLocalControl()
        if localStatus != "ok" {
            let round = ProbeRoundInfo(
                mode: runtime.mode,
                proxy_port: port,
                path_ambiguous: false,
                local_control: localStatus,
                targets: [],
                all_targets_ok: false,
                all_targets_timed_out: false,
                round_incomplete: false,
                elapsed_ms: (monotonicNow() - m0) * 1000.0,
                exit_changed_since_prev: false,
                timestamp: ts
            )
            return (round, nil)
        }

        let proxyURL = "http://127.0.0.1:\(port)"
        let reqTimeout = max(1.0, timeoutOverride ?? 5.0)

        // Run the two lightweight HTTPS 204 probes concurrently so neither target starves
        // the other and dead nodes fail in ~reqTimeout instead of 2x reqTimeout.
        var results = Array<TargetProbeInfo?>(repeating: nil, count: targetURLs.count)
        let lock = NSLock()
        let group = DispatchGroup()
        for (idx, spec) in targetURLs.enumerated() {
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                let (res, _) = self.runCurl(
                    alias: spec.alias,
                    url: spec.url,
                    host: spec.host,
                    expectedCode: spec.code,
                    expectedContains: "",
                    timeoutSec: reqTimeout,
                    proxyURL: proxyURL,
                    captureBody: false
                )
                lock.lock()
                results[idx] = res
                lock.unlock()
                group.leave()
            }
        }
        group.wait()
        let targets = results.compactMap { $0 }
        let roundIncomplete = targets.count < targetURLs.count

        var exitFP: String?
        var exitChanged = false
        let allOkNow = targets.count >= 2 && targets.allSatisfy(\.ok) && !roundIncomplete
        if checkTrace || allOkNow {
            let traceTimeout = min(3.5, reqTimeout)
            let (tr, body) = runCurl(
                alias: "trace-diag",
                url: traceURL,
                host: "www.cloudflare.com",
                expectedCode: 200,
                expectedContains: "ip=",
                timeoutSec: traceTimeout,
                proxyURL: proxyURL,
                captureBody: true
            )
            if tr.ok, let fp = extractTraceIP(body) {
                if let prev = preExitFingerprint, prev != fp {
                    exitChanged = true
                }
                exitFP = fp
            }
        }

        let allOk = targets.count >= 2 && targets.allSatisfy(\.ok) && !roundIncomplete
        let allTimedOut = targets.count >= 2 && !roundIncomplete
            && targets.allSatisfy { timeoutErrorKinds.contains($0.error_kind) }

        let round = ProbeRoundInfo(
            mode: runtime.mode,
            proxy_port: port,
            path_ambiguous: false,
            local_control: localStatus,
            targets: targets,
            all_targets_ok: allOk,
            all_targets_timed_out: allTimedOut,
            round_incomplete: roundIncomplete,
            elapsed_ms: (monotonicNow() - m0) * 1000.0,
            exit_changed_since_prev: exitChanged,
            timestamp: ts
        )
        return (round, exitFP)
    }

    func isTimeoutKind(_ kind: String) -> Bool {
        timeoutErrorKinds.contains(kind)
    }

    func isNonSwitchable(_ round: ProbeRoundInfo) -> String? {
        for t in round.targets where nonSwitchableKinds.contains(t.error_kind) {
            return "\(t.alias) 返回 \(t.error_kind)（\(t.error_detail)），停止自动轮换"
        }
        return nil
    }

    private func extractTraceIP(_ body: String) -> String? {
        for line in body.split(separator: "\n") {
            if line.hasPrefix("ip=") {
                let ip = line.dropFirst(3).trimmingCharacters(in: .whitespacesAndNewlines)
                if !ip.isEmpty { return ip }
            }
        }
        return nil
    }

    func classify(
        rc: Int32,
        meta: [String: Any],
        stderr: String,
        viaProxy: Bool,
        alias: String,
        host: String,
        expectedCode: Int,
        expectedContains: String,
        body: String
    ) -> TargetProbeInfo {
        let hc = Int("\(meta["http_connect"] ?? "0")") ?? 0
        let code = Int("\(meta["http_code"] ?? "0")") ?? 0
        let connMs = (Double("\(meta["time_connect"] ?? "0")") ?? 0.0) * 1000.0
        let tlsMs = (Double("\(meta["time_appconnect"] ?? "0")") ?? 0.0) * 1000.0
        let ttfbMs = (Double("\(meta["time_starttransfer"] ?? "0")") ?? 0.0) * 1000.0
        let totalMs = (Double("\(meta["time_total"] ?? "0")") ?? 0.0) * 1000.0
        let errLine = "curl exit \(rc)"

        func fail(_ kind: String, _ detail: String) -> TargetProbeInfo {
            TargetProbeInfo(
                alias: alias, url_host: host, ok: false, expected_code: expectedCode,
                http_connect_code: hc, http_code: code, connect_ms: connMs, tls_ms: tlsMs,
                ttfb_ms: ttfbMs, total_ms: totalMs, curl_exit_code: Int(rc),
                error_kind: kind, error_detail: detail
            )
        }

        // 1. TLS / Cert errors FIRST
        if [35, 51, 58, 60, 77].contains(rc) {
            return fail("tls_cert_error", errLine.isEmpty ? "curl TLS/cert exit \(rc)" : errLine)
        }
        // 2. Auth / rate limit
        if [401, 403, 429].contains(code) {
            return fail("http_rate_or_auth", "HTTP \(code)")
        }
        // 3. Redirects
        if [301, 302, 303, 307, 308].contains(code) {
            return fail("captive_or_redirect", "HTTP \(code) redirect")
        }

        if rc == 0 {
            if code != expectedCode {
                let kind = (expectedCode == 204 && code == 200) ? "captive_or_redirect" : "http_bad_status"
                return fail(kind, "Expected HTTP \(expectedCode), got \(code)")
            }
            if !expectedContains.isEmpty && !body.contains(expectedContains) {
                return fail("captive_or_redirect", "Body missing expected marker")
            }
            return TargetProbeInfo(
                alias: alias, url_host: host, ok: true, expected_code: expectedCode,
                http_connect_code: hc, http_code: code, connect_ms: connMs, tls_ms: tlsMs,
                ttfb_ms: ttfbMs, total_ms: totalMs, curl_exit_code: 0,
                error_kind: "none", error_detail: ""
            )
        }

        if viaProxy && rc == 7 { return fail("proxy_refused", errLine) }
        if viaProxy && hc == 200 && code == 0 {
            if rc == 28 {
                return fail(tlsMs == 0.0 ? "tls_handshake_timeout" : "ttfb_timeout", errLine)
            }
            return fail([52, 56].contains(rc) ? "dns_or_network" : "unknown", errLine)
        }
        if rc == 28 {
            return fail((hc == 0 && connMs == 0.0) ? "connect_timeout" : "timeout", errLine)
        }
        if [6, 45, 52, 56].contains(rc) { return fail("dns_or_network", errLine) }
        return fail("unknown", errLine)
    }

    private func runCurl(
        alias: String,
        url: String,
        host: String,
        expectedCode: Int,
        expectedContains: String,
        timeoutSec: Double,
        proxyURL: String?,
        captureBody: Bool
    ) -> (TargetProbeInfo, String) {
        let fmt = #"{"http_connect":"%{http_connect}","http_code":"%{http_code}","time_connect":"%{time_connect}","time_appconnect":"%{time_appconnect}","time_starttransfer":"%{time_starttransfer}","time_total":"%{time_total}"}"#
        var args = [
            "-q", "-sS", "--max-filesize", "16384",
            "--max-time", String(format: "%.2f", max(0.5, timeoutSec)),
            "--connect-timeout", String(format: "%.2f", min(max(0.5, timeoutSec), 3.0)),
            "-w", "\n" + fmt
        ]
        if !(captureBody || !expectedContains.isEmpty) {
            args.append(contentsOf: ["-o", "/dev/null"])
        }
        if let p = proxyURL {
            args.append(contentsOf: ["--noproxy", "", "-x", p])
        } else {
            args.append(contentsOf: ["--noproxy", "*"])
        }
        args.append(url)

        let (rc, stdout, stderr) = runCmdRaw("/usr/bin/curl", args, timeout: timeoutSec + 2.5)
        var body = ""
        var meta: [String: Any] = [:]
        if let nl = stdout.lastIndex(of: "\n") {
            let metaStr = String(stdout[stdout.index(after: nl)...]).trimmingCharacters(in: .whitespacesAndNewlines)
            if captureBody || !expectedContains.isEmpty {
                body = String(stdout[..<nl])
            }
            if let d = metaStr.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
                meta = obj
            }
        } else if captureBody {
            body = stdout
        }
        let prefixBody = String(body.prefix(4096))
        let res = classify(
            rc: rc, meta: meta, stderr: stderr, viaProxy: proxyURL != nil,
            alias: alias, host: host, expectedCode: expectedCode,
            expectedContains: expectedContains, body: prefixBody
        )
        return (res, prefixBody)
    }

    private func runCmd(_ path: String, _ args: [String], timeout: Double) -> String? {
        let (rc, out, _) = runCmdRaw(path, args, timeout: timeout)
        return rc == 0 ? out : nil
    }

    private func runCmdRaw(_ path: String, _ args: [String], timeout: Double) -> (Int32, String, String) {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: path)
        proc.arguments = args
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        let done = DispatchSemaphore(value: 0)
        proc.terminationHandler = { _ in done.signal() }
        do {
            try proc.run()
        } catch {
            return (127, "", error.localizedDescription)
        }
        if done.wait(timeout: .now() + timeout) == .timedOut {
            proc.terminate()
            if done.wait(timeout: .now() + 0.3) == .timedOut {
                kill(proc.processIdentifier, SIGKILL)
                _ = done.wait(timeout: .now() + 0.3)
            }
            return (124, "", "process timeout")
        }
        let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
        let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
        return (
            proc.terminationStatus,
            String(data: outData, encoding: .utf8) ?? "",
            String(data: errData, encoding: .utf8) ?? ""
        )
    }
}
