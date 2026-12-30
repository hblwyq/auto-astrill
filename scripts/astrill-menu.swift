// Read-only probe. No AX actions or configuration access.
import Cocoa
import ApplicationServices

func fail(_ reason: String) -> Never {
    fputs(reason + "\n", stderr)
    exit(2)
}
func attr(_ e: AXUIElement, _ key: String) -> CFTypeRef? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(e, key as CFString, &v) == .success else { return nil }
    return v
}
func children(_ e: AXUIElement) -> [AXUIElement] {
    attr(e, "AXChildren") as? [AXUIElement] ?? []
}
func title(_ e: AXUIElement) -> String { attr(e,"AXTitle") as? String ?? "" }
func role(_ e: AXUIElement) -> String { attr(e,"AXRole") as? String ?? "" }
struct Item: Encodable {
    let group: String, name: String, mark: String, pressable: Bool
    init(_ e: AXUIElement, group: String) {
        self.group = group
        name = title(e)
        mark = attr(e,"AXMenuItemMarkChar") as? String ?? ""
        var actions: CFArray?
        AXUIElementCopyActionNames(e, &actions)
        pressable = (attr(e,"AXEnabled") as? Bool == true) && (actions as? [String] ?? []).contains("AXPress")
    }
}
let args = Array(CommandLine.arguments.dropFirst())
if !(args.isEmpty || args == ["--list"] || (args.count == 2 && args.first == "--preview")) {
    fail("Usage: astrill-menu [--list | --preview 'exact favorite name']")
}
guard AXIsProcessTrusted() else { fail("Accessibility permission required") }
let apps = NSRunningApplication.runningApplications(withBundleIdentifier:"com.astrill.astrill")
guard apps.count == 1 else { fail("Expected one running Astrill app") }
let app = AXUIElementCreateApplication(apps[0].processIdentifier)
AXUIElementSetMessagingTimeout(app, 3.0)
guard let bar = attr(app,"AXExtrasMenuBar"), CFGetTypeID(bar) == AXUIElementGetTypeID() else { fail("No AXExtrasMenuBar") }
let fav = "Favorite servers"
let groups = [fav,"Americas","Europe","Asia","Africa"]
let menus = children(bar as! AXUIElement).flatMap(children).filter { role($0) == "AXMenu" && children($0).map(title).contains(fav) }
guard menus.count == 1 else { fail("Cannot identify a unique English server menu") }
let root = children(menus[0])
var items: [Item] = []
var counts = [String:Int]()
for group in groups {
    let parents = root.filter { role($0) == "AXMenuItem" && title($0) == group }
    guard parents.count == 1 else { fail("Missing or ambiguous group: " + group) }
    let sub = children(parents[0]).filter { role($0) == "AXMenu" }
    guard sub.count == 1 else { fail("No unique submenu for " + group) }
    let rows = children(sub[0]).filter { role($0) == "AXMenuItem" && !title($0).isEmpty && children($0).isEmpty }
    counts[group] = rows.count
    items += rows.map { Item($0,group:group) }
}
let regions = Set(items.filter { $0.group != fav }.map(\.name))
let shortcuts = root.filter { regions.contains(title($0)) }.map { Item($0,group:"Shortcut") }
let marked = (items + shortcuts).filter { !$0.mark.isEmpty }
let markedNames = Set(marked.map(\.name))
// Only report attributes containing exact known server names. Do not print raw status text.
let statusFields = ["AXTitle", "AXDescription", "AXHelp", "AXValue", "AXTitleUIElement"]
var hints = [String:[String]]()
for icon in children(bar as! AXUIElement) {
    for key in statusFields {
        guard let text = attr(icon,key) as? String else { continue }
        let found = regions.filter { text.contains($0) }.sorted()
        if !found.isEmpty { hints[key] = found }
    }
}
var windowRoles = [String:Int]()
func inspectWindow(_ el: AXUIElement, depth: Int) {
    guard depth <= 8 else { return }
    let kind = role(el)
    windowRoles[kind,default:0] += 1
    guard ["AXWindow","AXScrollArea","AXStaticText","AXGroup","AXButton","AXPopUpButton"].contains(kind) else { return }
    for key in ["AXTitle","AXHelp","AXDescription","AXValueDescription"] {
        guard let text = attr(el,key) as? String else { continue }
        let names = regions.filter { text.contains($0) }.sorted()
        if !names.isEmpty { hints[kind + "." + key] = names }
    }
    for child in children(el).prefix(100) { inspectWindow(child,depth:depth+1) }
}
for w in attr(app,"AXWindows") as? [AXUIElement] ?? [] { inspectWindow(w,depth:0) }
let selectionFlags = root.filter { regions.contains(title($0)) && (attr($0,"AXSelected") as? Bool == true) }.map(title)
let otherMarks = root.filter { !regions.contains(title($0)) && !(attr($0,"AXMenuItemMarkChar") as? String ?? "").isEmpty }.map(title)
struct Report: Encodable {
    let windowRoles: [String:Int], nameHints: [String:[String]], selectedShortcuts: [String], markedControls: [String]
    let counts: [String:Int], uniqueRegionalNames: Int, shortcuts: Int, enabledPressEntries: Int
    let markedEntries: [Item], uniqueMarkedName: String?, rows: [Item]?, preview: Item?
}
var preview: Item?
if args.first == "--preview" {
    let matches = items.filter { $0.group == fav && $0.name == args[1] }
    guard matches.count == 1 && matches[0].pressable else { fail("Expected one enabled exact favorite with AXPress") }
    preview = matches[0]
}
let report = Report(windowRoles:windowRoles,nameHints:hints,selectedShortcuts:selectionFlags,markedControls:otherMarks,counts:counts,uniqueRegionalNames:regions.count,shortcuts:shortcuts.count,enabledPressEntries:items.filter(\.pressable).count,markedEntries:marked,uniqueMarkedName:markedNames.count == 1 ? markedNames.first : nil,rows:args == ["--list"] ? items : nil,preview:preview)
let encoder = JSONEncoder()
encoder.outputFormatting = [.prettyPrinted,.sortedKeys]
print(String(decoding:try encoder.encode(report),as:UTF8.self))
