import Foundation
import AppKit
import Darwin

final class ControlServer {
    private let engine: CoreEngine
    private let socketPath: String
    private var serverFD: Int32 = -1
    private var ownerFD: Int32 = -1
    private let acceptQueue = DispatchQueue(label: "org.autoastrill.menubar.ipc.accept")
    private let handlerQueue = DispatchQueue(label: "org.autoastrill.menubar.ipc.handle", attributes: .concurrent)

    init(engine: CoreEngine) {
        self.engine = engine
        self.socketPath = engine.socketFileURL.path
    }

    func start() throws {
        try FileManager.default.createDirectory(
            at: engine.runtimeDir,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        let owner = open(engine.lockFileURL.path, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0o600)
        guard owner >= 0 else { throw POSIXError(.EACCES) }
        defer { if ownerFD < 0 { Darwin.close(owner) } }
        guard flock(owner, LOCK_EX | LOCK_NB) == 0 else { throw POSIXError(.EBUSY) }
        var info = stat()
        if lstat(socketPath, &info) == 0 {
            guard info.st_uid == getuid(), (info.st_mode & S_IFMT) == S_IFSOCK,
                  unlink(socketPath) == 0 else { throw POSIXError(.EEXIST) }
        }

        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw NSError(domain: "ControlServer", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "socket() failed"])
        }
        var noSigPipe: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketPath.utf8CString)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard pathBytes.count <= maxLen else {
            Darwin.close(fd)
            throw NSError(domain: "ControlServer", code: 1, userInfo: [NSLocalizedDescriptionKey: "control.sock path too long"])
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: maxLen) { dst in
                for (i, b) in pathBytes.enumerated() { dst[i] = b }
            }
        }

        let bindRes = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.bind(fd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindRes == 0 else {
            let e = errno
            Darwin.close(fd)
            throw NSError(domain: "ControlServer", code: Int(e), userInfo: [NSLocalizedDescriptionKey: "bind() failed errno=\(e)"])
        }
        guard chmod(socketPath, 0o600) == 0 else {
            Darwin.close(fd)
            unlink(socketPath)
            throw POSIXError(.EACCES)
        }

        guard Darwin.listen(fd, 16) == 0 else {
            let e = errno
            Darwin.close(fd)
            unlink(socketPath)
            throw NSError(domain: "ControlServer", code: Int(e), userInfo: [NSLocalizedDescriptionKey: "listen() failed errno=\(e)"])
        }

        self.serverFD = fd
        self.ownerFD = owner

        acceptQueue.async { [weak self] in
            self?.acceptLoop(listener: fd)
        }
    }

    func stop() {
        guard ownerFD >= 0 else { return }
        if serverFD >= 0 {
            Darwin.shutdown(serverFD, SHUT_RDWR)
            Darwin.close(serverFD)
            serverFD = -1
        }
        unlink(socketPath)
        Darwin.close(ownerFD)
        ownerFD = -1
    }

    private func acceptLoop(listener: Int32) {
        while true {
            var clientAddr = sockaddr_un()
            var clientLen = socklen_t(MemoryLayout<sockaddr_un>.size)
            let cfd = withUnsafeMutablePointer(to: &clientAddr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                    Darwin.accept(listener, sa, &clientLen)
                }
            }
            if cfd < 0 {
                if errno == EINTR { continue }
                break
            }
            var uid: uid_t = 0
            var gid: gid_t = 0
            guard getpeereid(cfd, &uid, &gid) == 0, uid == getuid() else {
                Darwin.close(cfd)
                continue
            }
            var noSig: Int32 = 1
            setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &noSig, socklen_t(MemoryLayout<Int32>.size))
            handlerQueue.async { [weak self] in
                self?.handleClient(fd: cfd)
            }
        }
    }

    private func handleClient(fd: Int32) {
        defer { Darwin.close(fd) }
        var tv = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        var requestData = Data()
        var buf = [UInt8](repeating: 0, count: 4096)
        while requestData.count < 65536 {
            let n = Darwin.read(fd, &buf, buf.count)
            if n <= 0 { break }
            requestData.append(contentsOf: buf[0..<n])
            if buf[0..<n].contains(0x0A) { break }
        }
        guard requestData.last == 10, requestData.count <= 65536,
              let req = try? JSONDecoder().decode(IPCRequest.self, from: requestData) else {
            sendJSON(fd: fd, IPCResponse(ok: false, data: nil, error: "Invalid JSON IPC request", message: nil))
            return
        }

        let resp = dispatch(req)
        sendJSON(fd: fd, resp)
    }

    private func sendJSON(fd: Int32, _ resp: IPCResponse) {
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys]
        guard var data = try? enc.encode(resp) else { return }
        data.append(0x0A)
        data.withUnsafeBytes { raw in
            guard let ptr = raw.baseAddress else { return }
            var sent = 0
            while sent < data.count {
                let w = Darwin.write(fd, ptr.advanced(by: sent), data.count - sent)
                if w <= 0 { break }
                sent += w
            }
        }
    }

    private func dispatch(_ req: IPCRequest) -> IPCResponse {
        let params = req.params ?? [:]
        func invalid() -> IPCResponse {
            IPCResponse(ok: false, data: nil, error: "参数无效", message: "参数无效，未执行操作")
        }
        let allowed: [String: Set<String>] = [
            "switch": ["target", "dry_run"],
            "recover": ["max_attempts", "budget_sec", "dry_run", "force"],
            "scan": ["limit", "return_to"],
            "discover": ["limit", "regional_only", "dry_run"],
            "curate": ["include_regional", "switch_to_best"],
            "schedule": ["subcommand", "hour"],
            "auto": ["minutes", "subcommand"],
            "history": ["limit"],
        ]
        guard Set(params.keys).isSubset(of: allowed[req.action] ?? []) else { return invalid() }
        for key in ["dry_run", "force", "regional_only", "include_regional", "switch_to_best"] {
            if let value = params[key], value.boolValue == nil { return invalid() }
        }
        for key in ["limit", "max_attempts"] {
            if let value = params[key], !(1...1000).contains(value.intValue ?? 0) { return invalid() }
        }
        for key in ["minutes", "budget_sec"] {
            if let value = params[key], !(1...86400).contains(value.doubleValue ?? 0) { return invalid() }
        }
        if let hourVal = params["hour"], !(0...23).contains(hourVal.intValue ?? -1) { return invalid() }
        switch req.action {
        case "ping":
            return IPCResponse(ok: true, data: .object(["pid": .int(Int(ProcessInfo.processInfo.processIdentifier))]), error: nil, message: "pong")

        case "status":
            let snap = engine.statusSnapshot()
            return IPCResponse(ok: true, data: .fromEncodable(snap), error: nil, message: nil)

        case "favorites":
            if case .failure(let err) = engine.refreshFavorites() {
                return IPCResponse(ok: false, data: nil, error: err.localizedDescription, message: nil)
            }
            let rows = engine.rankedFavorites(includeQuarantined: true)
            let payload: [String: AnyCodable] = [
                "ranked": .fromEncodable(rows),
                "unique_regional_names": .int(engine.uniqueRegionalCount())
            ]
            return IPCResponse(ok: true, data: .object(payload), error: nil, message: nil)

        case "probe":
            let round = engine.runProbeNow()
            return IPCResponse(ok: round.all_targets_ok, data: .fromEncodable(round), error: nil, message: nil)

        case "switch":
            guard let target = params["target"]?.stringValue, !target.isEmpty else {
                return IPCResponse(ok: false, data: nil, error: "Missing target", message: "缺少 target 参数")
            }
            let dryRun = params["dry_run"]?.boolValue ?? false
            let res = engine.switchSingle(target: target, dryRun: dryRun)
            return IPCResponse(ok: res.ok, data: .fromEncodable(res), error: res.ok ? nil : res.message, message: res.message)

        case "recover":
            let maxAttempts = params["max_attempts"]?.intValue ?? 8
            let budget = params["budget_sec"]?.doubleValue ?? 90.0
            let dryRun = params["dry_run"]?.boolValue ?? false
            let force = params["force"]?.boolValue ?? false
            let res = engine.recoverNow(maxAttempts: maxAttempts, budgetSec: budget, dryRun: dryRun, force: force)
            return IPCResponse(ok: res.ok, data: .fromEncodable(res), error: res.ok ? nil : res.message, message: res.message)

        case "scan":
            if let ret = params["return_to"] {
                switch ret {
                case .null, .string: break
                default: return invalid()
                }
            }
            let limit = params["limit"]?.intValue ?? 8
            let returnTo = params["return_to"]?.stringValue
            let res = engine.scanFavorites(limit: limit, returnTo: returnTo)
            return IPCResponse(ok: res.ok, data: .fromEncodable(res), error: res.message, message: res.message)

        case "discover":
            let limit = params["limit"]?.intValue ?? 16
            let regionalOnly = params["regional_only"]?.boolValue ?? false
            let dryRun = params["dry_run"]?.boolValue ?? false
            let res = engine.discoverWorkingNodes(limit: limit, regionalOnly: regionalOnly, dryRun: dryRun)
            return IPCResponse(ok: res.ok, data: .fromEncodable(res), error: res.ok ? nil : res.message, message: res.message)

        case "curate":
            let includeRegional = params["include_regional"]?.boolValue ?? true
            let switchToBest = params["switch_to_best"]?.boolValue ?? true
            let res = engine.runFullCuration(includeRegional: includeRegional, switchToBest: switchToBest, isScheduled: false)
            return IPCResponse(ok: res.ok, data: .fromEncodable(res), error: res.ok ? nil : res.message, message: res.message)

        case "schedule":
            let sub = params["subcommand"]?.stringValue ?? "status"
            let hour = params["hour"]?.intValue
            let (ok, msg, st) = engine.handleScheduleControl(subcommand: sub, hour: hour)
            var data = AnyCodable.fromEncodable(st)
            if case .object(var dict) = data {
                dict["message"] = .string(msg)
                data = .object(dict)
            }
            return IPCResponse(ok: ok, data: data, error: ok ? nil : msg, message: msg)

        case "auto":
            let sub = params["subcommand"]?.stringValue ?? ""
            let mins = params["minutes"]?.doubleValue ?? 30.0
            let (ok, msg) = engine.handleAutoControl(subcommand: sub, minutes: mins)
            return IPCResponse(ok: ok, data: .object(["message": .string(msg)]), error: ok ? nil : msg, message: msg)

        case "cancel":
            engine.cancelCurrentTask()
            return IPCResponse(ok: true, data: nil, error: nil, message: "已发送停止信号")

        case "history":
            let limit = params["limit"]?.intValue ?? 30
            let events = engine.readRecentEvents(limit: limit)
            if let d = try? JSONSerialization.data(withJSONObject: events),
               let decoded = try? JSONDecoder().decode(AnyCodable.self, from: d) {
                return IPCResponse(ok: true, data: .object(["events": decoded]), error: nil, message: nil)
            }
            return IPCResponse(ok: true, data: .object(["events": .array([])]), error: nil, message: nil)

        case "shutdown":
            engine.cancelCurrentTask()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
                NSApplication.shared.terminate(nil)
            }
            return IPCResponse(ok: true, data: nil, error: nil, message: "shutting down")

        default:
            return IPCResponse(ok: false, data: nil, error: "Unknown action: \(req.action)", message: nil)
        }
    }
}
