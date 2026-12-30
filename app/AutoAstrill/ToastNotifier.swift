import Cocoa

/// Non-activating, auto-dismissing floating HUD toast so notifications never linger
/// on screen or pile up in macOS Notification Center.
final class ToastNotifier {
    private var panel: NSPanel?
    private var dismissWorkItem: DispatchWorkItem?

    func show(title: String, subtitle: String, body: String, duration: Double = 4.5) {
        DispatchQueue.main.async { [weak self] in
            self?.present(title: title, subtitle: subtitle, body: body, duration: duration)
        }
    }

    private func present(title: String, subtitle: String, body: String, duration: Double) {
        dismissWorkItem?.cancel()
        dismissWorkItem = nil

        let width: CGFloat = 340
        let padX: CGFloat = 14
        let padY: CGFloat = 12

        let titleField = makeLabel(text: title, font: .systemFont(ofSize: 13, weight: .semibold), color: .white)
        let subField = makeLabel(text: subtitle, font: .systemFont(ofSize: 11, weight: .medium), color: NSColor.white.withAlphaComponent(0.72))
        let bodyField = makeLabel(text: body, font: .systemFont(ofSize: 12, weight: .regular), color: NSColor.white.withAlphaComponent(0.92))
        bodyField.maximumNumberOfLines = 3

        let stack = NSStackView(views: [titleField, subField, bodyField])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 4
        stack.translatesAutoresizingMaskIntoConstraints = false

        let contentWidth = width - padX * 2
        let textHeight = titleField.fittingHeight(width: contentWidth)
            + subField.fittingHeight(width: contentWidth)
            + bodyField.fittingHeight(width: contentWidth)
            + 8
        let height = max(68, min(132, textHeight + padY * 2))

        let visual = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        visual.material = .hudWindow
        visual.blendingMode = .behindWindow
        visual.state = .active
        visual.appearance = NSAppearance(named: .darkAqua)
        visual.wantsLayer = true
        visual.layer?.cornerRadius = 12
        visual.layer?.masksToBounds = true
        visual.layer?.borderWidth = 1
        visual.layer?.borderColor = NSColor.white.withAlphaComponent(0.14).cgColor

        visual.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: visual.leadingAnchor, constant: padX),
            stack.trailingAnchor.constraint(equalTo: visual.trailingAnchor, constant: -padX),
            stack.topAnchor.constraint(equalTo: visual.topAnchor, constant: padY),
            stack.bottomAnchor.constraint(lessThanOrEqualTo: visual.bottomAnchor, constant: -padY),
        ])

        let targetFrame = computeFrame(width: width, height: height)
        let toastPanel: NSPanel
        if let existing = panel {
            toastPanel = existing
            toastPanel.setFrame(targetFrame, display: true)
            toastPanel.contentView = visual
        } else {
            let p = NSPanel(
                contentRect: targetFrame,
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            p.level = .statusBar
            p.isOpaque = false
            p.backgroundColor = .clear
            p.hasShadow = true
            p.ignoresMouseEvents = true
            p.hidesOnDeactivate = false
            p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]
            p.contentView = visual
            p.alphaValue = 0.0
            p.orderFrontRegardless()
            self.panel = p
            toastPanel = p
        }

        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.18
            toastPanel.animator().alphaValue = 1.0
        }

        let work = DispatchWorkItem { [weak self] in
            guard let self = self, let p = self.panel else { return }
            NSAnimationContext.runAnimationGroup({ ctx in
                ctx.duration = 0.35
                p.animator().alphaValue = 0.0
            }, completionHandler: {
                p.orderOut(nil)
            })
        }
        dismissWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + duration, execute: work)
    }

    private func computeFrame(width: CGFloat, height: CGFloat) -> NSRect {
        let mouseLoc = NSEvent.mouseLocation
        let screen = NSScreen.screens.first(where: { $0.frame.contains(mouseLoc) }) ?? NSScreen.main ?? NSScreen.screens.first
        let visible = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let x = visible.maxX - width - 16
        let y = visible.maxY - height - 12
        return NSRect(x: x, y: y, width: width, height: height)
    }

    private func makeLabel(text: String, font: NSFont, color: NSColor) -> NSTextField {
        let label = NSTextField(labelWithString: text)
        label.font = font
        label.textColor = color
        label.lineBreakMode = .byWordWrapping
        label.maximumNumberOfLines = 1
        label.setContentCompressionResistancePriority(.required, for: .horizontal)
        return label
    }
}

private extension NSTextField {
    func fittingHeight(width: CGFloat) -> CGFloat {
        let bounds = cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 200)) ?? NSSize(width: width, height: 18)
        return ceil(bounds.height)
    }
}
