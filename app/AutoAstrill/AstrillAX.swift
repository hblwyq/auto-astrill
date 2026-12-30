import Cocoa
import ApplicationServices

enum AXControlError: Error, LocalizedError {
    case operationStopped
    case permissionDenied
    case astrillNotUniquelyRunning(Int)
    case noTrayMenuBar
    case unreadableChildren
    case astrillDisconnected
    case missingGroup(String)
    case targetNotFound(String)
    case ambiguousTarget(String)
    case targetDisabled(String)
    case pressFailed(AXError)

    var errorDescription: String? {
        switch self {
        case .operationStopped: return "已取消、路径变化或预算不足，未点击"
        case .permissionDenied:
            return "AutoAstrill.app 尚未获得 macOS 辅助功能权限，请在菜单栏点击「授权辅助功能」"
        case .astrillNotUniquelyRunning(let n):
            return "Astrill 未运行或存在多个进程（count=\(n)）"
        case .noTrayMenuBar:
            return "无法读取 Astrill 状态栏菜单（AXExtrasMenuBar 不可用）"
        case .unreadableChildren:
            return "无法读取 Astrill 菜单子项"
        case .astrillDisconnected:
            return "检测到 Astrill 当前处于断开状态（Toggle ON），为尊重用户操作已中止自动切换"
        case .missingGroup(let g):
            return "未找到菜单分组：\(g)"
        case .targetNotFound(let name):
            return "收藏夹中未找到精确节点：\(name)"
        case .ambiguousTarget(let name):
            return "收藏夹中存在多个同名节点：\(name)"
        case .targetDisabled(let name):
            return "目标节点当前不可点击：\(name)"
        case .pressFailed(let err):
            return "AXPress 调用失败（code=\(err.rawValue)），节点状态未知"
        }
    }
}

struct LiveFavoritesInfo {
    let favorites: [String]
    let regionalEntries: [LiveServerEntry]
    let uniqueRegionalNames: Int
    let enabledPressEntries: Int

    init(favorites: [String], regionalEntries: [LiveServerEntry] = [], uniqueRegionalNames: Int, enabledPressEntries: Int) {
        self.favorites = favorites
        self.regionalEntries = regionalEntries
        self.uniqueRegionalNames = uniqueRegionalNames
        self.enabledPressEntries = enabledPressEntries
    }
}

class AstrillAXController {
    private let bundleId = "com.astrill.astrill"
    private let axLock = NSLock()
    static let allowedGroups: Set<String> = ["Favorite servers", "Asia", "Americas", "Europe", "Africa"]
    static let regionalGroups: [String] = ["Asia", "Americas", "Europe", "Africa"]

    /// Lower score = higher priority for curated regional fallback & discovery.
    /// Returns nil for servers outside preferred priority regions to avoid blind clicking across 200+ random nodes.
    static func regionalPriorityScore(group: String, name: String) -> Int? {
        let lower = name.lowercased()
        let isChinaOpt = lower.contains("for china") || lower.contains("china supercharged") || lower.contains("[china]")
        let isSupercharged = lower.contains("supercharged")
        let is10G = lower.contains("10g") || lower.contains("op1")
        let isAsiaCore = ["hong kong", "japan", "singapore", "taiwan", "korea"].contains { lower.contains($0) }
        let isUSWest = ["los angeles", "san jose", "seattle", "san francisco", "fremont"].contains { lower.contains($0) }

        if group == "Asia" {
            if isChinaOpt { return 10 }
            if isSupercharged { return 20 }
            if isAsiaCore && is10G { return 30 }
            if isAsiaCore { return 40 }
            return nil
        }
        if group == "Americas" {
            if isChinaOpt { return 15 }
            if isUSWest && isSupercharged { return 25 }
            if isUSWest && is10G { return 35 }
            if isUSWest { return 45 }
            return nil
        }
        if group == "Europe" {
            if isSupercharged || is10G { return 60 }
            return nil
        }
        return nil
    }

    func isProcessTrusted() -> Bool {
        AXIsProcessTrusted()
    }

    @discardableResult
    func requestPermission() -> Bool {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        return AXIsProcessTrustedWithOptions(opts)
    }

    private func attr(_ el: AXUIElement, _ key: String) -> CFTypeRef? {
        var val: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, key as CFString, &val) == .success else { return nil }
        return val
    }

    private func text(_ el: AXUIElement, _ key: String) -> String {
        attr(el, key) as? String ?? ""
    }

    private func children(_ el: AXUIElement) -> [AXUIElement] {
        attr(el, "AXChildren") as? [AXUIElement] ?? []
    }

    private func childCount(_ el: AXUIElement) -> Int {
        var count: CFIndex = 0
        if AXUIElementGetAttributeValueCount(el, "AXChildren" as CFString, &count) == .success {
            return count
        }
        return children(el).count
    }

    private func locateTrayRootMenu() -> Result<([AXUIElement], Bool), AXControlError> {
        guard isProcessTrusted() else { return .failure(.permissionDenied) }
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: bundleId)
        guard apps.count == 1 else { return .failure(.astrillNotUniquelyRunning(apps.count)) }
        let app = AXUIElementCreateApplication(apps[0].processIdentifier)
        AXUIElementSetMessagingTimeout(app, 1.5)
        guard let bar = attr(app, "AXExtrasMenuBar"), CFGetTypeID(bar) == AXUIElementGetTypeID() else {
            return .failure(.noTrayMenuBar)
        }
        let icons = children(bar as! AXUIElement).filter { text($0, "AXRole") == "AXMenuBarItem" }
        guard icons.count == 1 else { return .failure(.noTrayMenuBar) }
        let menus = children(icons[0]).filter { text($0, "AXRole") == "AXMenu" }
        guard menus.count == 1 else { return .failure(.noTrayMenuBar) }
        let root = children(menus[0])
        let isConnected = root.contains { text($0, "AXRole") == "AXMenuItem" && text($0, "AXTitle") == "Toggle OFF" }
        let isDisconnected = root.contains { text($0, "AXRole") == "AXMenuItem" && text($0, "AXTitle") == "Toggle ON" }
        return .success((root, isConnected && !isDisconnected))
    }

    private func findLeaf(in root: [AXUIElement], group: String, requireConnected: Bool, targetName: String) -> Result<AXUIElement, AXControlError> {
        let hasToggleOff = root.contains { text($0, "AXRole") == "AXMenuItem" && text($0, "AXTitle") == "Toggle OFF" }
        let hasToggleOn = root.contains { text($0, "AXRole") == "AXMenuItem" && text($0, "AXTitle") == "Toggle ON" }
        if requireConnected && (!hasToggleOff || hasToggleOn) {
            return .failure(.astrillDisconnected)
        }
        guard Self.allowedGroups.contains(group) else {
            return .failure(.missingGroup(group))
        }
        guard let parent = root.first(where: { text($0, "AXRole") == "AXMenuItem" && text($0, "AXTitle") == group }) else {
            return .failure(.missingGroup(group))
        }
        guard let subMenu = children(parent).first(where: { text($0, "AXRole") == "AXMenu" }) else {
            return .failure(.missingGroup("\(group) submenu"))
        }
        let rows = children(subMenu).filter {
            text($0, "AXRole") == "AXMenuItem" && text($0, "AXTitle") == targetName && children($0).isEmpty
        }
        guard rows.count == 1 else {
            return rows.isEmpty ? .failure(.targetNotFound(targetName)) : .failure(.ambiguousTarget(targetName))
        }
        let target = rows[0]
        var actionsRef: CFArray?
        let enabled = (attr(target, "AXEnabled") as? Bool) == true
        let actionsOk = AXUIElementCopyActionNames(target, &actionsRef) == .success
            && (actionsRef as? [String] ?? []).contains("AXPress")
        guard enabled && actionsOk else {
            return .failure(.targetDisabled(targetName))
        }
        return .success(target)
    }

    func fetchLiveFavorites() -> Result<LiveFavoritesInfo, AXControlError> {
        axLock.lock()
        defer { axLock.unlock() }
        switch locateTrayRootMenu() {
        case .failure(let err):
            return .failure(err)
        case .success(let (root, _)):
            guard let favParent = root.first(where: { text($0, "AXRole") == "AXMenuItem" && text($0, "AXTitle") == "Favorite servers" }),
                  let favMenu = children(favParent).first(where: { text($0, "AXRole") == "AXMenu" }) else {
                return .failure(.missingGroup("Favorite servers"))
            }
            var favs: [String] = []
            var seen = Set<String>()
            for item in children(favMenu) {
                let name = text(item, "AXTitle")
                guard !name.isEmpty, text(item, "AXRole") == "AXMenuItem", childCount(item) == 0 else { continue }
                guard seen.insert(name).inserted else { return .failure(.ambiguousTarget(name)) }
                favs.append(name)
            }
            var regionalNames = Set<String>()
            var regionalEntries: [LiveServerEntry] = []
            var seenRegional = Set<String>()
            for g in Self.regionalGroups {
                if let p = root.first(where: { text($0, "AXRole") == "AXMenuItem" && text($0, "AXTitle") == g }),
                   let m = children(p).first(where: { text($0, "AXRole") == "AXMenu" }) {
                    for row in children(m) {
                        let t = text(row, "AXTitle")
                        guard !t.isEmpty, text(row, "AXRole") == "AXMenuItem", childCount(row) == 0 else { continue }
                        regionalNames.insert(t)
                        if seenRegional.insert(t).inserted {
                            regionalEntries.append(LiveServerEntry(name: t, group: g))
                        }
                    }
                }
            }
            return .success(LiveFavoritesInfo(
                favorites: favs,
                regionalEntries: regionalEntries,
                uniqueRegionalNames: regionalNames.count,
                enabledPressEntries: favs.count
            ))
        }
    }

    func previewFavorite(_ exactName: String) -> Result<String, AXControlError> {
        previewServer(exactName, group: "Favorite servers")
    }

    func previewServer(_ exactName: String, group: String = "Favorite servers") -> Result<String, AXControlError> {
        let trimmed = exactName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .failure(.targetNotFound(exactName)) }
        axLock.lock()
        defer { axLock.unlock() }
        switch locateTrayRootMenu() {
        case .failure(let err): return .failure(err)
        case .success(let (root, _)):
            switch findLeaf(in: root, group: group, requireConnected: true, targetName: trimmed) {
            case .failure(let err): return .failure(err)
            case .success: return .success("\(group) / \(trimmed)")
            }
        }
    }

    func pressFavorite(_ exactName: String, authorize: () -> Bool) -> Result<Void, AXControlError> {
        pressServer(exactName, group: "Favorite servers", authorize: authorize)
    }

    func pressServer(_ exactName: String, group: String = "Favorite servers", authorize: () -> Bool) -> Result<Void, AXControlError> {
        let trimmed = exactName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .failure(.targetNotFound(exactName)) }
        return locateTrayRootMenu().flatMap { root, _ in
            findLeaf(in: root, group: group, requireConnected: true, targetName: trimmed).flatMap { target in
                guard authorize() else { return .failure(.operationStopped) }
                let rc = AXUIElementPerformAction(target, kAXPressAction as CFString)
                guard rc == .success else { return .failure(.pressFailed(rc)) }
                return .success(())
            }
        }
    }
}
