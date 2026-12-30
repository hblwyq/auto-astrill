// One explicit selection in the English Astrill tray menu. No fuzzy/global fallback.
import Cocoa
import ApplicationServices

func stop(_ reason: String, code: Int32 = 2) -> Never {
    fputs(reason + "\n", stderr)
    exit(code)
}

func attr(_ el: AXUIElement, _ key: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &value) == .success else { return nil }
    return value
}

func text(_ el: AXUIElement, _ key: String) -> String {
    attr(el, key) as? String ?? ""
}

func kids(_ el: AXUIElement) -> [AXUIElement] {
    guard let value = attr(el, "AXChildren") as? [AXUIElement] else {
        stop("Unreadable AX children")
    }
    return value
}

func one(_ list: [AXUIElement], _ role: String, _ name: String? = nil) -> AXUIElement {
    let matches = list.filter { text($0, "AXRole") == role && (name == nil || text($0, "AXTitle") == name) }
    guard matches.count == 1 else {
        stop("Missing or ambiguous \(role) \(name ?? "")")
    }
    return matches[0]
}

let args = Array(CommandLine.arguments.dropFirst())
let usage = "用法：press-favorite --preview|--press '完整收藏名' | --check-permission | --request-permission"

if args == ["-h"] || args == ["--help"] {
    print(usage)
    exit(0)
}

for a in args where a.contains("‘") || a.contains("’") || a.contains("“") || a.contains("”") {
    stop("检测到中文弯引号（\(a)），请改用英文单引号 '...' 或双引号 \"...\"。\n\(usage)")
}

let checkOnly = (args == ["--check-permission"] || args == ["--request-permission"])
if !checkOnly {
    guard args.count == 2, ["--preview", "--press"].contains(args[0]),
          !args[1].trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
        stop("参数格式不正确（收到 \(args.count) 个参数：\(args)）。\n\(usage)")
    }
}

let shouldPrompt = (args == ["--request-permission"])
let trusted = shouldPrompt
    ? AXIsProcessTrustedWithOptions([kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary)
    : AXIsProcessTrusted()

guard trusted else {
    let term = ProcessInfo.processInfo.environment["TERM_PROGRAM"] ?? "未知"
    stop(
        "权限不足：当前终端/应用没有 macOS「辅助功能」权限（AXIsProcessTrusted=false，TERM_PROGRAM=\(term)）。\n"
        + "处理方式：\n"
        + "  1. 运行 `./bin/press-favorite --request-permission` 触发系统授权弹窗；\n"
        + "  2. 或打开「系统设置 → 隐私与安全性 → 辅助功能」，添加并勾选运行该命令的终端/IDE App；\n"
        + "  3. 授权后运行 `./bin/press-favorite --check-permission` 确认输出 `AX permission OK`。\n"
        + "本次未执行任何点击。"
    )
}

if checkOnly {
    print("AX permission OK")
    exit(0)
}

let targetName = args[1].trimmingCharacters(in: .whitespacesAndNewlines)
let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "com.astrill.astrill")
guard apps.count == 1 else { stop("Astrill 未运行或存在多个实例（数量：\(apps.count)）") }

let app = AXUIElementCreateApplication(apps[0].processIdentifier)
AXUIElementSetMessagingTimeout(app, 3.0)
guard let bar = attr(app, "AXExtrasMenuBar"), CFGetTypeID(bar) == AXUIElementGetTypeID() else {
    stop("无法读取 Astrill 状态栏菜单（AXExtrasMenuBar 不可用）")
}

let icon = one(kids(bar as! AXUIElement), "AXMenuBarItem")
let menu = one(kids(icon), "AXMenu")
let root = kids(menu)
_ = one(root, "AXMenuItem", "Toggle OFF")
let fav = one(root, "AXMenuItem", "Favorite servers")
let target = one(kids(one(kids(fav), "AXMenu")), "AXMenuItem", targetName)

var actions: CFArray?
guard kids(target).isEmpty,
      attr(target, "AXEnabled") as? Bool == true,
      AXUIElementCopyActionNames(target, &actions) == .success,
      (actions as? [String] ?? []).contains("AXPress") else {
    stop("目标菜单项 '\(targetName)' 不是可点击的启用叶子节点")
}

if args[0] == "--press" {
    let result = AXUIElementPerformAction(target, "AXPress" as CFString)
    guard result == .success else {
        stop("AXPress 执行失败（code=\(result.rawValue)），节点状态未知")
    }
    print("AXPress accepted: \(targetName) (selection unverified)")
} else {
    print("preview OK: \(targetName)")
}
