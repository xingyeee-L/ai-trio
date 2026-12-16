import AppKit

/// 一个角色的精灵表：4 帧横排（0 正常、1 呼吸、2 眨眼、3 呼吸+眨眼）
struct Sprite {
    let frames: [CGImage]
    let w: Int
    let h: Int

    init?(named name: String) {
        guard let url = Bundle.main.url(forResource: name, withExtension: "png"),
              let src = CGImageSourceCreateWithURL(url as CFURL, nil),
              let sheet = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return nil }
        let fw = sheet.width / 4
        let cut = (0..<4).compactMap { sheet.cropping(to: CGRect(x: $0 * fw, y: 0, width: fw, height: sheet.height)) }
        if cut.count != 4 { return nil }
        w = fw
        h = sheet.height
        frames = cut
    }
}

/// 头顶的状态小标记，8×10 像素格
private func mark(_ st: String, _ f: Int) -> [(Int, Int, NSColor)] {
    func pts(_ p: [(Int, Int)], _ c: NSColor, dy: Int = 0) -> [(Int, Int, NSColor)] { p.map { ($0.0, $0.1 + dy, c) } }
    switch st {
    case "rest":
        let z = f % 3
        return pts([(3, 0), (4, 0), (5, 0), (4, 1), (3, 2), (4, 2), (5, 2), (0, 4), (1, 4), (1, 5), (0, 6), (1, 6)],
                   NSColor(srgbRed: 0.62, green: 0.69, blue: 1, alpha: 1), dy: 3 - z)
    case "wait":
        return pts([(2, 1), (3, 0), (4, 0), (5, 1), (5, 2), (4, 3), (3, 4), (3, 5), (3, 7)],
                   NSColor(srgbRed: 0.88, green: 0.56, blue: 0, alpha: 1), dy: f % 2)
    case "err":
        return f % 2 == 0 ? pts([(3, 1), (3, 2), (3, 3), (3, 4), (3, 5), (4, 1), (4, 2), (4, 3), (4, 4), (4, 5), (3, 7), (4, 7), (3, 8), (4, 8)],
                                NSColor(srgbRed: 0.85, green: 0.26, blue: 0.29, alpha: 1)) : []
    case "done":
        let big = [(3, 0), (3, 1), (1, 2), (2, 2), (4, 2), (5, 2), (3, 2), (3, 3), (3, 4)]
        let small = [(6, 6), (5, 7), (6, 7), (7, 7), (6, 8)]
        return pts(f % 2 == 0 ? big : small, NSColor(srgbRed: 1, green: 0.8, blue: 0.2, alpha: 1))
    case "work":
        // 三个点轮流亮，像在打字
        let on = f % 4
        return (0..<3).flatMap { i -> [(Int, Int, NSColor)] in
            let c = i < on ? NSColor(srgbRed: 0.18, green: 0.64, blue: 0.42, alpha: 1) : NSColor(white: 0.6, alpha: 0.6)
            return [(i * 3, 6, c), (i * 3 + 1, 6, c), (i * 3, 7, c), (i * 3 + 1, 7, c)]
        }
    default:
        return []
    }
}

/// 漫画对话气泡：状态变了或有新回复时弹出来，几秒后淡出
struct Bubble {
    enum Tone { case talk, done, err }
    var text: String
    var tone: Tone
    var born: Date
    /// 是 AI 的回复（不是状态提示）：排队时不会被状态提示顶掉
    var reply = false
    var life: TimeInterval { min(10, 4 + Double(text.count) * 0.1) }
}

final class PetView: NSView, NSViewToolTipOwner {
    var sprites: [Who: Sprite] = [:]
    var snap: Snapshot?
    var online = true
    /// 整体大小（1 = 原图一格一点）。可在 minScale…maxScale 之间自由调
    static let minScale: CGFloat = 0.4, maxScale: CGFloat = 1.6
    var scale: CGFloat = 0.5 { didSet { relayout() } }
    /// 用户捏合或 ⌥+滚轮改了大小
    var onResize: ((CGFloat) -> Void)?
    var onClickAgent: ((Who, NSRect) -> Void)?
    var onMenu: ((NSEvent) -> Void)?
    var onMoved: (() -> Void)?

    /// 取当前时间；离屏检查图时换成固定时刻
    var clock: () -> Date = { Date() }

    private var tickCount = 0
    private var lastState: [Who: String] = [:]
    private var lastSay: [Who: String] = [:]
    private var primed = false
    private(set) var bubbles: [Who: Bubble] = [:]
    private var pending: [Who: Bubble] = [:]
    private var animTimer: Timer?
    private var dragStart: NSPoint?
    private var dragged = false
    /// 头顶留给气泡的高度：够三个两行气泡上下错开
    private var bubbleH: CGFloat {
        let lineH = ceil(bubbleFont.ascender - bubbleFont.descender + bubbleFont.leading)
        return 3 * (lineH * 2.4 + 12 + 5) + 12
    }
    private var bubbleFont: NSFont { .systemFont(ofSize: min(18, max(13, (12 + 4 * scale).rounded())), weight: .semibold) }
    /// 窗口顶边到小人头顶的距离（这一段只有气泡，平时是透明的）
    var spriteTop: CGFloat { bubbleH }
    /// 叠加物（标记、桌子、跳动幅度）的像素格大小，随大小档位变化，至少 2pt
    var pu: CGFloat { max(2, (4 * scale).rounded()) }
    private var maxH: CGFloat { (Who.allCases.compactMap { sprites[$0] }.map { CGFloat($0.h) }.max() ?? 0) * scale }
    private var deskH: CGFloat { (maxH * 0.22 / pu).rounded() * pu }

    override var isFlipped: Bool { true }

    /// 每个角色在视图里的位置：并排坐、底边对齐，相邻两人略微重叠显得挨在一起
    func spriteRect(_ who: Who) -> NSRect {
        var x = pu * 3
        for w in Who.allCases {
            guard let s = sprites[w] else { continue }
            let sw = CGFloat(s.w) * scale, sh = CGFloat(s.h) * scale
            let r = NSRect(x: x, y: bubbleH + maxH - sh, width: sw, height: sh)
            if w == who { return r }
            x += sw - 10 * scale
        }
        return .zero
    }

    /// 小桌：盖住三人腰部以下
    var deskRect: NSRect {
        let rs = Who.allCases.filter { sprites[$0] != nil }.map(spriteRect)
        guard let first = rs.first, let last = rs.last else { return .zero }
        return NSRect(x: first.minX - pu * 2, y: bubbleH + maxH - deskH, width: last.maxX - first.minX + pu * 4, height: deskH)
    }

    /// 桌板在屏幕上的位置（待办看板要正好接在它下面）
    func deskOnScreen() -> NSRect? {
        guard let win = window, deskRect.width > 0 else { return nil }
        return win.convertToScreen(convert(deskRect, to: nil))
    }

    func preferredSize() -> NSSize {
        let d = deskRect
        return NSSize(width: max(d.maxX + pu * 3, 200), height: bubbleH + maxH + pu * 2)
    }

    /// 改大小时底边不动、左右以中线为准，再整体收回屏幕可见范围内
    func relayout() {
        guard let win = window else { return }
        let old = win.frame
        let size = preferredSize()
        var f = NSRect(x: old.midX - size.width / 2, y: old.minY, width: size.width, height: size.height)
        // 只按看得见的部分收回屏幕：头顶给气泡留的透明区可以伸出菜单栏，桌子下面那条透明边可以伸出底边
        if let scr = win.screen ?? NSScreen.main {
            f.origin.x = min(max(f.minX, scr.frame.minX), scr.frame.maxX - f.width)
            f.origin.y = min(max(f.minY, scr.frame.minY - pu * 2), scr.visibleFrame.maxY + spriteTop - f.height)
        }
        win.setFrame(f, display: true)
        rebuildToolTips()
        needsDisplay = true
    }

    func update(_ s: Snapshot?) {
        online = s != nil
        // 断线时不记状态，免得重新连上时三个人一起冒泡
        guard let s else { needsDisplay = true; return }
        snap = s
        let now = clock()
        for w in Who.allCases {
            let st = state(w)
            let say = s.agents[w.rawValue]?.say
            if primed {
                // 新回复优先；没有新回复、但状态变了，就说一句状态
                if let say, say.at != lastSay[w], let at = parseISO(say.at), now.timeIntervalSince(at) < 120 {
                    push(w, Bubble(text: say.text, tone: st == "err" ? .err : st == "done" ? .done : .talk, born: now, reply: true))
                } else if st != lastState[w], let text = phrase(w, st) {
                    push(w, Bubble(text: text, tone: st == "err" ? .err : st == "done" ? .done : .talk, born: now))
                }
            }
            if let say { lastSay[w] = say.at }
            lastState[w] = st
        }
        primed = true
        needsDisplay = true
    }

    private func phrase(_ w: Who, _ st: String) -> String? {
        switch st {
        case "work":
            guard let t = snap?.agents[w.rawValue]?.task, !t.isEmpty else { return "开工啦" }
            return "收到：" + (t.count > 18 ? String(t.prefix(17)) + "…" : t)
        case "wait": return "等你回复～"
        case "done": return "搞定！"
        case "err": return "哎呀，出错了"
        default: return nil
        }
    }

    /// 同一个人上一句刚冒出来不到 2 秒，新的先排着，免得一闪而过
    private func push(_ w: Who, _ b: Bubble) {
        if let cur = bubbles[w], clock().timeIntervalSince(cur.born) < 2 {
            if pending[w]?.reply == true && !b.reply { return }
            pending[w] = b
        } else {
            bubbles[w] = b
        }
        startAnimating()
    }

    private func housekeep() {
        let now = clock()
        for w in Who.allCases {
            if var p = pending[w], bubbles[w].map({ now.timeIntervalSince($0.born) >= 2 }) ?? true {
                p.born = now
                bubbles[w] = p
                pending[w] = nil
            }
            if let b = bubbles[w], now.timeIntervalSince(b.born) > b.life { bubbles[w] = nil }
        }
    }

    /// 有气泡时 30 帧刷新，让弹出和淡出顺滑；没有气泡就停掉
    private func startAnimating() {
        guard animTimer == nil else { return }
        animTimer = Timer.scheduledTimer(withTimeInterval: 1.0 / 30, repeats: true) { [weak self] t in
            guard let self else { t.invalidate(); return }
            self.housekeep()
            self.needsDisplay = true
            if self.bubbles.isEmpty && self.pending.isEmpty {
                t.invalidate()
                self.animTimer = nil
            }
        }
    }

    func tick() {
        tickCount += 1
        housekeep()
        needsDisplay = true
    }

    func state(_ w: Who) -> String {
        guard online, let a = snap?.agents[w.rawValue] else { return "rest" }
        return stateName[a.state] != nil ? a.state : "rest"
    }

    // MARK: 绘制

    override func draw(_ dirtyRect: NSRect) {
        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        // 原图一格正好落在整数个屏幕像素上时保持像素硬边；落在半格上时用平滑缩放，免得线条粗细不一
        let ratio = scale * (window?.backingScaleFactor ?? 2)
        ctx.interpolationQuality = abs(ratio - ratio.rounded()) < 0.01 ? .none : .high
        let f = tickCount
        var overlays: [(Who, NSRect, String, Int)] = []
        for w in Who.allCases {
            guard let s = sprites[w] else { continue }
            let st = state(w)
            var r = spriteRect(w)
            var frame = 0
            // 每个角色错开节拍，三个人不会同步摆动
            let t = f + (Who.allCases.firstIndex(of: w) ?? 0) * 3
            switch st {
            case "work":
                frame = t % 2
                if t % 13 == 0 { frame = 2 }
            case "wait":
                frame = (t / 3) % 2
                if t % 11 == 0 { frame += 2 }
            case "done":
                let hop: [CGFloat] = [0, 3, 5, 3, 0, 0]
                r.origin.y -= hop[t % hop.count] * pu
                frame = 0
            case "err":
                r.origin.x += (t % 2 == 0 ? -1 : 1) * pu / 2
                frame = 0
            default: // rest：闭眼慢慢呼吸
                frame = 2 + (t / 4) % 2
            }
            ctx.saveGState()
            if st == "rest" { ctx.setAlpha(0.88) }
            // 翻转坐标系下画位图要先把 y 轴翻回来
            ctx.translateBy(x: r.minX, y: r.maxY)
            ctx.scaleBy(x: 1, y: -1)
            ctx.draw(s.frames[frame], in: CGRect(x: 0, y: 0, width: r.width, height: r.height))
            ctx.restoreGState()
            overlays.append((w, r, st, t))
        }
        drawDesk()
        // 标记、气泡在所有人和桌子之上，不会被旁边的人挡住
        for (w, r, st, t) in overlays {
            // 头顶标记：放在头的右上方
            let px = pu
            let mx = r.maxX - 9 * px, my = r.minY + 2 * px
            for (x, y, c) in mark(st, t) {
                c.setFill()
                NSRect(x: mx + CGFloat(x) * px, y: my + CGFloat(y) * px, width: px, height: px).fill()
            }
            if let a = snap?.agents[w.rawValue], (a.running ?? 0) > 1 { drawBadge("×\(a.running!)", at: NSPoint(x: r.minX + 4, y: r.minY + 4)) }
        }
        if online {
            drawBubbles(ctx)
        } else {
            drawComic(ctx, Bubble(text: "看板服务没连上", tone: .err, born: .distantPast), box: layoutBox("看板服务没连上", over: spriteRect(.claude)), over: spriteRect(.claude), age: 1, alpha: 1)
        }
    }

    /// 像素小桌：桌面一条亮边、正面木板，正面每人一盏小灯（干活绿、等你橙、出错红、休息暗）
    private func drawDesk() {
        let d = deskRect
        guard d.width > 0 else { return }
        let outline = NSColor(srgbRed: 0.24, green: 0.15, blue: 0.1, alpha: 1)
        let top = NSColor(srgbRed: 0.78, green: 0.53, blue: 0.33, alpha: 1)
        let front = NSColor(srgbRed: 0.6, green: 0.38, blue: 0.23, alpha: 1)
        let grain = NSColor(srgbRed: 0.52, green: 0.32, blue: 0.19, alpha: 1)
        outline.setFill(); d.fill()
        top.setFill(); NSRect(x: d.minX + pu, y: d.minY + pu, width: d.width - pu * 2, height: pu * 2).fill()
        front.setFill(); NSRect(x: d.minX + pu, y: d.minY + pu * 4, width: d.width - pu * 2, height: d.height - pu * 5).fill()
        outline.setFill(); NSRect(x: d.minX + pu, y: d.minY + pu * 3, width: d.width - pu * 2, height: pu).fill()
        grain.setFill()
        var gx = d.minX + pu * 6
        while gx < d.maxX - pu * 6 {
            NSRect(x: gx, y: d.minY + pu * 6, width: pu * 4, height: pu).fill()
            gx += pu * 14
        }
        for w in Who.allCases where sprites[w] != nil {
            let r = spriteRect(w)
            let c: NSColor = !online ? .systemGray : [
                "work": NSColor(srgbRed: 0.35, green: 0.95, blue: 0.55, alpha: 1),
                "wait": NSColor(srgbRed: 1, green: 0.66, blue: 0.1, alpha: 1),
                "err": NSColor(srgbRed: 0.95, green: 0.3, blue: 0.3, alpha: 1),
                "done": NSColor(srgbRed: 1, green: 0.85, blue: 0.3, alpha: 1),
            ][state(w)] ?? NSColor(srgbRed: 0.35, green: 0.25, blue: 0.2, alpha: 1)
            let lamp = NSRect(x: (r.midX / pu).rounded() * pu - pu, y: d.maxY - pu * 4, width: pu * 2, height: pu * 2)
            outline.setFill(); lamp.insetBy(dx: -pu / 2, dy: -pu / 2).fill()
            c.setFill(); lamp.fill()
        }
    }

    private var textAttrs: [NSAttributedString.Key: Any] {
        let para = NSMutableParagraphStyle()
        para.lineBreakMode = .byWordWrapping
        para.alignment = .center
        return [.font: bubbleFont, .paragraphStyle: para]
    }

    /// 气泡大小：最宽约一个半人宽、且不超过窗口一半（左右两人的气泡能并排），最多两行，多出来的用省略号
    private func layoutBox(_ text: String, over r: NSRect) -> NSRect {
        let maxW = min(bounds.width * 0.48, max(132, r.width * 1.5))
        let lineH = ceil(bubbleFont.ascender - bubbleFont.descender + bubbleFont.leading)
        // 中文字形比系统字体估出来的行高要高，留两成余量，不然放大字号后第二行会被挤掉
        let fit = (text as NSString).boundingRect(with: NSSize(width: maxW - 20, height: lineH * 2.4),
                                                  options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine],
                                                  attributes: textAttrs)
        let w = min(maxW, ceil(fit.width) + 20), h = min(lineH * 2.4, ceil(fit.height)) + 12
        var b = NSRect(x: r.midX - w / 2, y: r.minY - 6 - h, width: w, height: h)
        b.origin.x = min(max(3, b.minX), bounds.width - w - 4)
        return b
    }

    /// 先冒出来的离头近；后冒出来的撞上了就往上挪，最多挪到窗口顶
    private func drawBubbles(_ ctx: CGContext) {
        let now = clock()
        var placed: [NSRect] = []
        let order = Who.allCases
        let list = bubbles.sorted {
            $0.value.born != $1.value.born ? $0.value.born < $1.value.born
                : order.firstIndex(of: $0.key)! < order.firstIndex(of: $1.key)!
        }
        for (w, b) in list {
            let r = spriteRect(w)
            var box = layoutBox(b.text, over: r)
            while let hit = placed.first(where: { $0.insetBy(dx: -3, dy: -3).intersects(box) }) {
                box.origin.y = hit.minY - 5 - box.height
            }
            box.origin.y = max(2, box.minY)
            placed.append(box)
            let age = now.timeIntervalSince(b.born)
            drawComic(ctx, b, box: box, over: r, age: age, alpha: CGFloat(min(1, max(0, (b.life - age) / 0.35))))
        }
    }

    private func drawComic(_ ctx: CGContext, _ b: Bubble, box: NSRect, over r: NSRect, age: TimeInterval, alpha: CGFloat) {
        let ink = b.tone == .err ? NSColor(srgbRed: 0.78, green: 0.16, blue: 0.2, alpha: 1) : NSColor(srgbRed: 0.1, green: 0.1, blue: 0.2, alpha: 1)
        let paper: NSColor = b.tone == .done ? NSColor(srgbRed: 1, green: 0.96, blue: 0.78, alpha: 1)
            : b.tone == .err ? NSColor(srgbRed: 1, green: 0.93, blue: 0.93, alpha: 1) : .white
        // 尾巴从气泡底边指向头顶
        let tip = NSPoint(x: min(max(r.midX + 6, box.minX + 12), box.maxX - 4), y: min(r.minY + 4, box.maxY + 14))
        let baseX = min(max(r.midX, box.minX + 14), box.maxX - 14)
        let body = NSBezierPath(roundedRect: box, xRadius: 9, yRadius: 9)
        let tail = NSBezierPath()
        tail.move(to: NSPoint(x: baseX - 6, y: box.maxY - 2))
        tail.line(to: tip)
        tail.line(to: NSPoint(x: baseX + 6, y: box.maxY - 2))
        tail.close()
        // 弹出：0.12 秒放大过头，再回弹到原大小（以尾巴尖为中心）
        let s: CGFloat = age < 0.12 ? 0.4 + CGFloat(age / 0.12) * 0.75 : age < 0.24 ? 1.15 - CGFloat((age - 0.12) / 0.12) * 0.15 : 1
        ctx.saveGState()
        ctx.setAlpha(alpha)
        ctx.translateBy(x: tip.x, y: tip.y)
        ctx.scaleBy(x: s, y: s)
        ctx.translateBy(x: -tip.x, y: -tip.y)
        // 漫画感：右下错开一点的硬阴影 + 粗描边。先画两倍宽的描边再填色，接缝处的线就被盖掉了
        let shadow = NSAffineTransform()
        shadow.translateX(by: 2, yBy: 2)
        NSColor(white: 0, alpha: 0.22).setFill()
        (shadow.transform(body)).fill()
        ink.setStroke()
        for p in [body, tail] { p.lineWidth = 4; p.lineJoinStyle = .round; p.stroke() }
        paper.setFill()
        body.fill()
        tail.fill()
        var attrs = textAttrs
        attrs[.foregroundColor] = ink
        (b.text as NSString).draw(with: box.insetBy(dx: 10, dy: 6),
                                  options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine], attributes: attrs)
        ctx.restoreGState()
    }

    private func drawBadge(_ text: String, at p: NSPoint) {
        let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 11, weight: .heavy), .foregroundColor: NSColor.white]
        let size = (text as NSString).size(withAttributes: attrs)
        let b = NSRect(x: p.x, y: p.y, width: size.width + 10, height: 16)
        NSColor(srgbRed: 0.85, green: 0.26, blue: 0.29, alpha: 1).setFill()
        NSBezierPath(roundedRect: b, xRadius: 8, yRadius: 8).fill()
        (text as NSString).draw(at: NSPoint(x: b.minX + 5, y: b.minY + 1), withAttributes: attrs)
    }

    // MARK: 鼠标：点角色弹面板，拖动挪位置，右键出菜单，悬停看任务

    private func agentAt(_ p: NSPoint) -> Who? {
        // 桌子下面那截按左右位置归给对应的人；重叠处给后画的（右边）那位
        Who.allCases.reversed().first { w in
            let r = spriteRect(w)
            let body = NSRect(x: r.minX + r.width * 0.12, y: r.minY, width: r.width * 0.76, height: r.height)
            return body.contains(p)
        }
    }

    /// 屏幕坐标下鼠标是否压在某个小人身上（空白处要让鼠标穿透到下面的窗口）
    func isOverAgent(screenPoint: NSPoint) -> Bool {
        guard let win = window else { return false }
        let inWin = win.convertPoint(fromScreen: screenPoint)
        return agentAt(convert(inWin, from: nil)) != nil
    }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func mouseDown(with event: NSEvent) {
        dragStart = NSEvent.mouseLocation
        dragged = false
    }

    override func mouseDragged(with event: NSEvent) {
        guard let start = dragStart, let win = window else { return }
        let now = NSEvent.mouseLocation
        let dx = now.x - start.x, dy = now.y - start.y
        if !dragged && hypot(dx, dy) < 3 { return }
        dragged = true
        win.setFrameOrigin(NSPoint(x: win.frame.minX + dx, y: win.frame.minY + dy))
        dragStart = now
    }

    override func mouseUp(with event: NSEvent) {
        defer { dragStart = nil }
        if dragged { onMoved?(); return }
        let p = convert(event.locationInWindow, from: nil)
        if let w = agentAt(p) { onClickAgent?(w, spriteRect(w)) }
    }

    override func rightMouseDown(with event: NSEvent) { onMenu?(event) }

    // 触控板双指捏合，或按住 ⌥ 滚动，直接调大小
    override func magnify(with event: NSEvent) {
        onResize?(scale * (1 + event.magnification))
    }

    override func scrollWheel(with event: NSEvent) {
        guard event.modifierFlags.contains(.option) else { return super.scrollWheel(with: event) }
        let dy = event.hasPreciseScrollingDeltas ? event.scrollingDeltaY : event.scrollingDeltaY * 8
        onResize?(scale * (1 + dy * 0.004))
    }

    func rebuildToolTips() {
        removeAllToolTips()
        for w in Who.allCases { addToolTip(spriteRect(w), owner: self, userData: nil) }
    }

    func view(_ view: NSView, stringForToolTip tag: NSView.ToolTipTag, point: NSPoint, userData data: UnsafeMutableRawPointer?) -> String {
        guard let w = agentAt(point) else { return "" }
        let a = snap?.agents[w.rawValue]
        var lines = ["\(w.name) · \(stateName[state(w)] ?? "")"]
        if let t = a?.task, !t.isEmpty, state(w) != "rest" { lines.append(t) }
        if state(w) == "err", let d = a?.detail, !d.isEmpty { lines.append(d) }
        if let say = a?.say?.text { lines.append("最近一句：" + say) }
        return lines.joined(separator: "\n")
    }
}
