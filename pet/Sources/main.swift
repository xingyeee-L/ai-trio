import AppKit
import SwiftUI

/// 不抢焦点的透明悬浮窗
final class PetPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    // 不让系统把窗口顶边挡在菜单栏下面：窗口顶上是透明的气泡区，位置由我们自己按看得见的部分来限制
    override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect { frameRect }
    override var canBecomeMain: Bool { false }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    let feed = Feed()
    let model = PanelModel()
    let todo = TodoModel()
    var todoPanel: TodoPanel!
    var todoHost: NSHostingView<TodoCard>!
    var panel: PetPanel!
    var pet: PetView!
    var status: NSStatusItem!
    var popover = NSPopover()
    var hidden = false
    let defaults = UserDefaults.standard
    let fullURL = URL(string: "http://127.0.0.1:\(ProcessInfo.processInfo.environment["AIDASH_PORT"] ?? "8765")/")!

    func applicationDidFinishLaunching(_ n: Notification) {
        // 已经有一个桌宠在跑就退出，避免桌面上出现两组小人
        let me = ProcessInfo.processInfo.processIdentifier
        if NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "").contains(where: { $0.processIdentifier != me }) {
            NSApp.terminate(nil)
            return
        }

        pet = PetView()
        for w in Who.allCases { pet.sprites[w] = Sprite(named: w.rawValue) }
        let saved = CGFloat(defaults.double(forKey: "petScale"))
        pet.scale = saved > 0 ? min(PetView.maxScale, max(PetView.minScale, saved)) : 0.5

        panel = PetPanel(contentRect: NSRect(origin: .zero, size: pet.preferredSize()),
                         styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.level = .floating
        panel.hidesOnDeactivate = false
        // 跟随所有桌面；全屏 App 里不出现，看视频、开会时不打扰
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        panel.contentView = pet
        panel.setFrameOrigin(initialOrigin())
        panel.ignoresMouseEvents = true
        panel.orderFrontRegardless()
        setUpTodo()
        selfShotIfAsked()

        pet.onClickAgent = { [weak self] _, rect in self?.showPopover(relativeTo: rect, of: self!.pet) }
        pet.onMenu = { [weak self] e in self?.showMenu(e) }
        pet.onMoved = { [weak self] in self?.keepVisibleOnScreen(); self?.layoutTodo(); self?.savePosition() }
        pet.onResize = { [weak self] s in self?.applyScale(s) }

        model.openFull = { [weak self] in self?.openFull() }
        model.quit = { NSApp.terminate(nil) }
        popover.behavior = .transient
        popover.appearance = NSAppearance(named: .aqua)  // 面板是固定的纸色，箭头和边框跟着用浅色
        popover.contentViewController = NSHostingController(rootView: PanelView(m: model))

        status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        status.button?.target = self
        status.button?.action = #selector(statusClicked(_:))
        status.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        status.button?.toolTip = "三 AI 桌宠"
        updateStatusIcon()

        feed.onUpdate = { [weak self] s in
            guard let self else { return }
            self.pet.update(s)
            self.model.online = s != nil
            if let s { self.model.snap = s }
            self.updateStatusIcon()
        }
        feed.start()
        Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in self?.pet.tick() }

        // 鼠标在小人身上才接收点击，其余地方穿透给下面的窗口
        let follow: (NSEvent) -> Void = { [weak self] _ in self?.updateMousePassThrough() }
        NSEvent.addGlobalMonitorForEvents(matching: [.mouseMoved, .leftMouseDragged], handler: follow)
        NSEvent.addLocalMonitorForEvents(matching: [.mouseMoved, .leftMouseDragged]) { e in follow(e); return e }
        NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main) { [weak self] _ in
            self?.keepOnScreen()
        }

        if defaults.object(forKey: "autostart") == nil { setAutostart(true) }
    }

    // MARK: 位置

    private func initialOrigin() -> NSPoint {
        if defaults.object(forKey: "x") != nil {
            let p = NSPoint(x: defaults.double(forKey: "x"), y: defaults.double(forKey: "y"))
            if NSScreen.screens.contains(where: { $0.visibleFrame.insetBy(dx: -40, dy: -40).contains(p) }) { return p }
        }
        // 默认放在屏幕右下角，程序坞上方（visibleFrame 的底边就是程序坞顶部）
        let vf = (NSScreen.main ?? NSScreen.screens[0]).visibleFrame
        let size = pet.preferredSize()
        return NSPoint(x: vf.maxX - size.width - 12, y: vf.minY + 4)
    }

    private func savePosition() {
        defaults.set(panel.frame.minX, forKey: "x")
        defaults.set(panel.frame.minY, forKey: "y")
    }

    private func keepOnScreen() {
        let f = panel.frame
        if !NSScreen.screens.contains(where: { $0.visibleFrame.intersects(f) }) {
            defaults.removeObject(forKey: "x")
            panel.setFrameOrigin(initialOrigin())
        }
    }

    private func updateMousePassThrough() {
        guard !hidden else { return }
        let over = pet.isOverAgent(screenPoint: NSEvent.mouseLocation)
        if panel.ignoresMouseEvents == over { panel.ignoresMouseEvents = !over }
    }

    // MARK: 自查截图
    /// PET_SELFSHOT=目录 时：等几秒把自己的窗口截下来（截自己的窗口不需要录屏权限），再点开额度面板截一次，然后退出。
    /// 只给核对真实画面用，平时不会触发。
    func selfShotIfAsked() {
        guard let dir = ProcessInfo.processInfo.environment["PET_SELFSHOT"] else { return }
        let out = URL(fileURLWithPath: dir)
        try? FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
        func shoot(_ tag: String) {
            let me = ProcessInfo.processInfo.processIdentifier
            let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] ?? []
            for w in list where (w[kCGWindowOwnerPID as String] as? Int32) == me {
                guard let id = w[kCGWindowNumber as String] as? CGWindowID,
                      let img = CGWindowListCreateImage(.null, .optionIncludingWindow, id, [.boundsIgnoreFraming, .bestResolution]) else { continue }
                let rep = NSBitmapImageRep(cgImage: img)
                try? rep.representation(using: .png, properties: [:])?.write(to: out.appendingPathComponent("\(tag)-\(id).png"))
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 4) {
            shoot("pet")
            self.showPopover(relativeTo: self.pet.bounds, of: self.pet)
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { shoot("popover"); NSApp.terminate(nil) }
        }
    }

    // MARK: 面板与菜单

    private func showPopover(relativeTo rect: NSRect, of view: NSView) {
        if popover.isShown { popover.performClose(nil); return }
        NSApp.activate(ignoringOtherApps: true)
        popover.show(relativeTo: rect, of: view, preferredEdge: .maxY)
    }

    @objc private func statusClicked(_ sender: NSStatusBarButton) {
        if NSApp.currentEvent?.type == .rightMouseUp {
            showMenu(nil)
        } else {
            showPopover(relativeTo: sender.bounds, of: sender)
        }
    }

    private func showMenu(_ event: NSEvent?) {
        let menu = NSMenu()
        menu.addItem(withTitle: "完整面板", action: #selector(openFullAction), keyEquivalent: "").target = self
        menu.addItem(withTitle: hidden ? "显示小人" : "隐藏小人（勿扰）", action: #selector(toggleHidden), keyEquivalent: "").target = self
        let todoItem = NSMenuItem(title: "待办清单", action: #selector(toggleTodo), keyEquivalent: "")
        todoItem.target = self
        todoItem.state = todoWanted ? .on : .off
        menu.addItem(todoItem)
        // 大小：菜单里一条滑块，拖动时小人实时变大变小
        let sizeItem = NSMenuItem()
        let box = NSView(frame: NSRect(x: 0, y: 0, width: 230, height: 30))
        let label = NSTextField(labelWithString: "大小")
        label.font = .menuFont(ofSize: 0)
        label.frame = NSRect(x: 20, y: 6, width: 36, height: 18)
        let slider = NSSlider(value: Double(pet.scale), minValue: Double(PetView.minScale), maxValue: Double(PetView.maxScale),
                              target: self, action: #selector(sliderMoved(_:)))
        slider.isContinuous = true
        slider.frame = NSRect(x: 58, y: 5, width: 158, height: 20)
        slider.toolTip = "也可以在小人身上双指捏合，或按住 ⌥ 滚动"
        box.addSubview(label)
        box.addSubview(slider)
        sizeItem.view = box
        menu.addItem(sizeItem)
        menu.addItem(withTitle: "恢复默认大小", action: #selector(resetSize), keyEquivalent: "").target = self
        menu.addItem(withTitle: "回到右下角", action: #selector(resetPosition), keyEquivalent: "").target = self
        let auto = NSMenuItem(title: "开机自动启动", action: #selector(toggleAutostart), keyEquivalent: "")
        auto.target = self
        auto.state = autostartOn() ? .on : .off
        menu.addItem(auto)
        menu.addItem(.separator())
        menu.addItem(withTitle: "退出桌宠", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        if let event {
            NSMenu.popUpContextMenu(menu, with: event, for: pet)
        } else if let button = status.button {
            menu.popUp(positioning: nil, at: NSPoint(x: 0, y: button.bounds.height + 4), in: button)
        }
    }

    @objc private func openFullAction() { openFull() }
    private func openFull() {
        popover.performClose(nil)
        NSWorkspace.shared.open(fullURL)
    }

    @objc private func toggleHidden() {
        hidden.toggle()
        if hidden { todoPanel.orderOut(nil); panel.orderOut(nil) } else { panel.orderFrontRegardless(); showTodoIfWanted() }
    }

    @objc private func sliderMoved(_ slider: NSSlider) { applyScale(CGFloat(slider.doubleValue)) }
    @objc private func resetSize() { applyScale(0.5) }

    private func applyScale(_ s: CGFloat) {
        var v = min(PetView.maxScale, max(PetView.minScale, s))
        // 再大也不超过当前屏幕：按现在的尺寸等比估算放得下的最大值
        if let vf = (panel.screen ?? NSScreen.main)?.visibleFrame {
            let cur = pet.preferredSize()
            let fit = min(vf.width / cur.width, vf.height / cur.height) * pet.scale
            v = min(v, max(PetView.minScale, fit))
        }
        guard abs(v - pet.scale) > 0.001 else { return }
        pet.scale = v
        defaults.set(Double(v), forKey: "petScale")
        layoutTodo()
        savePosition()
    }

    @objc private func resetPosition() {
        defaults.removeObject(forKey: "x")
        panel.setFrameOrigin(initialOrigin())
        layoutTodo()
        savePosition()
    }

    // MARK: 待办清单：挂在小人下面，跟着一起移动

    private var todoWanted: Bool { defaults.object(forKey: "todoShown") as? Bool ?? true }

    private func setUpTodo() {
        todoHost = NSHostingView(rootView: TodoCard(m: todo))
        todoPanel = TodoPanel(contentRect: NSRect(origin: .zero, size: todoHost.fittingSize),
                              styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        todoPanel.isOpaque = false
        todoPanel.backgroundColor = .clear
        todoPanel.hasShadow = false
        todoPanel.level = .floating
        todoPanel.hidesOnDeactivate = false
        todoPanel.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        todoPanel.contentView = todoHost
        todo.onLayout = { [weak self] in self?.layoutTodo() }
        todo.start()
        showTodoIfWanted()
    }

    private func showTodoIfWanted() {
        guard todoWanted, !hidden else { return }
        if todoPanel.parent == nil { panel.addChildWindow(todoPanel, ordered: .above) }
        layoutTodo()
        todoPanel.orderFrontRegardless()
    }

    /// 看板挂在桌板正下方：宽度和桌板一样、顶边贴着桌板底边，不留缝；下面放不下就把小人整体往上挪
    private func layoutTodo() {
        guard let todoPanel, todoPanel.parent != nil, let desk = pet.deskOnScreen() else { return }
        let width = desk.width
        if todo.pu != pet.pu { todo.pu = pet.pu }
        if todo.width != width { todo.width = width }
        todoHost.layoutSubtreeIfNeeded()
        let size = NSSize(width: width, height: todoHost.fittingSize.height)
        var f = NSRect(x: desk.midX - width / 2, y: desk.minY - size.height, width: size.width, height: size.height)
        if keepVisibleOnScreen(todoHeight: size.height), let d = pet.deskOnScreen() {
            f.origin = NSPoint(x: d.midX - width / 2, y: d.minY - size.height)
        }
        todoPanel.setFrame(f, display: true)
    }

    /// 按看得见的部分把整组收回屏幕：小人的头最高到菜单栏下沿，桌子（或挂着的待办看板）最低到屏幕底边。
    /// 头顶给气泡留的透明区不算，所以拖动时上下都能贴边。挪动了就返回 true。
    @discardableResult
    private func keepVisibleOnScreen(todoHeight: CGFloat? = nil) -> Bool {
        guard let scr = panel.screen ?? NSScreen.main, let desk = pet.deskOnScreen() else { return false }
        let top = panel.frame.maxY - pet.spriteTop
        var bottom = desk.minY
        if let todoPanel, todoPanel.parent != nil { bottom -= todoHeight ?? todoPanel.frame.height }
        var dy: CGFloat = 0
        if top > scr.visibleFrame.maxY { dy = scr.visibleFrame.maxY - top }
        if bottom + dy < scr.frame.minY { dy = scr.frame.minY - bottom }
        let dx = min(max(desk.minX, scr.frame.minX), scr.frame.maxX - desk.width) - desk.minX
        guard dx != 0 || dy != 0 else { return false }
        panel.setFrameOrigin(NSPoint(x: panel.frame.minX + dx, y: panel.frame.minY + dy))
        return true
    }

    @objc private func toggleTodo() {
        defaults.set(!todoWanted, forKey: "todoShown")
        if todoWanted { showTodoIfWanted() } else { panel.removeChildWindow(todoPanel); todoPanel.orderOut(nil) }
    }

    // MARK: 菜单栏三色小点：休息灰、干活亮色、等你橙、出错红

    private func updateStatusIcon() {
        let img = NSImage(size: NSSize(width: 34, height: 14), flipped: false) { [weak self] _ in
            guard let self else { return false }
            for (i, w) in Who.allCases.enumerated() {
                let st = self.pet.state(w)
                let base: NSColor = [.gemini: NSColor(srgbRed: 0.42, green: 0.36, blue: 1, alpha: 1),
                                     .claude: NSColor(srgbRed: 0.94, green: 0.48, blue: 0.16, alpha: 1),
                                     .codex: NSColor(srgbRed: 0.1, green: 0.64, blue: 0.5, alpha: 1)][w]!
                let c: NSColor = !self.pet.online ? .systemGray :
                    st == "err" ? .systemRed : st == "wait" ? .systemOrange : st == "rest" ? NSColor.systemGray.withAlphaComponent(0.6) : base
                c.setFill()
                NSBezierPath(ovalIn: NSRect(x: 2 + CGFloat(i) * 11, y: 3, width: 8, height: 8)).fill()
            }
            return true
        }
        img.isTemplate = false
        status.button?.image = img
    }

    // MARK: 开机自动启动：在 ~/Library/LaunchAgents 放一个登录时启动本程序的配置

    private var agentPlist: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/LaunchAgents/com.aiworkflow.pet.plist")
    }

    private func autostartOn() -> Bool { FileManager.default.fileExists(atPath: agentPlist.path) }

    private func setAutostart(_ on: Bool) {
        defaults.set(on, forKey: "autostart")
        if on {
            let plist: [String: Any] = [
                "Label": "com.aiworkflow.pet",
                "ProgramArguments": ["/usr/bin/open", "-a", Bundle.main.bundlePath],
                "RunAtLoad": true,
            ]
            try? FileManager.default.createDirectory(at: agentPlist.deletingLastPathComponent(), withIntermediateDirectories: true)
            if let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) {
                try? data.write(to: agentPlist)
            }
        } else {
            try? FileManager.default.removeItem(at: agentPlist)
        }
    }

    @objc private func toggleAutostart() { setAutostart(!autostartOn()) }
}

let app = NSApplication.shared
if let i = CommandLine.arguments.firstIndex(of: "--render"), CommandLine.arguments.count >= i + 3 {
    Render.run(Array(CommandLine.arguments[(i + 1)...]))
}
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
