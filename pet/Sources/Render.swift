import AppKit
import SwiftUI

/// 检查用：AIPet --render 快照.json 输出目录
/// 用给定快照把桌宠（各动画帧）和小面板画成 PNG，不显示窗口，画完退出。
enum Render {
    static func run(_ args: [String]) -> Never {
        let snapURL = URL(fileURLWithPath: args[0]), out = URL(fileURLWithPath: args[1])
        guard let data = try? Data(contentsOf: snapURL), let snap = try? JSONDecoder().decode(Snapshot.self, from: data) else {
            FileHandle.standardError.write("读不了快照\n".data(using: .utf8)!)
            exit(1)
        }
        try? FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
        let pet = PetView()
        for w in Who.allCases { pet.sprites[w] = Sprite(named: w.rawValue) }
        pet.scale = Double(ProcessInfo.processInfo.environment["PET_SCALE"] ?? "") ?? 0.5
        pet.frame = NSRect(origin: .zero, size: pet.preferredSize())
        // 先喂一份“大家都在休息、没说话”的快照当起点，再喂真快照，这样状态变化和回复都会冒气泡
        let t0 = Date()
        pet.clock = { t0 }
        var calm = snap, fresh = snap
        for k in snap.agents.keys {
            calm.agents[k]?.state = "rest"
            calm.agents[k]?.say = nil
            if fresh.agents[k]?.say != nil { fresh.agents[k]?.say?.at = ISO8601DateFormatter().string(from: t0) }
        }
        pet.update(calm)
        pet.update(fresh)
        // pop-0：刚弹出放大过头的一瞬；pet-0..3：弹完之后的样子
        pet.clock = { t0.addingTimeInterval(0.12) }
        save(pet, to: out.appendingPathComponent("pop-0.png"), background: true)
        pet.clock = { t0.addingTimeInterval(1) }
        for f in 0..<4 {
            save(pet, to: out.appendingPathComponent("pet-\(f).png"), background: true)
            pet.tick()
        }
        let model = PanelModel()
        model.snap = snap
        let host = NSHostingView(rootView: PanelView(m: model))
        host.frame = NSRect(origin: .zero, size: host.fittingSize)
        for (name, look) in [("panel-light", NSAppearance.Name.aqua), ("panel-dark", .darkAqua)] {
            host.appearance = NSAppearance(named: look)
            host.layoutSubtreeIfNeeded()
            save(host, to: out.appendingPathComponent("\(name).png"), background: true)
        }
        // 待办看板：TODO_JSON 指向一份 /api/todos 的数据时，把小人和挂在桌板下的看板拼在一起画，
        // 看两者之间有没有缝（展开、收起各一张；桌宠颜色固定，深浅色只换背景）
        if let path = ProcessInfo.processInfo.environment["TODO_JSON"],
           let raw = try? Data(contentsOf: URL(fileURLWithPath: path)),
           let todo = try? JSONDecoder().decode(TodoView.self, from: raw) {
            let tm = TodoModel()
            tm.persist = false
            tm.data = todo
            tm.pu = pet.pu
            tm.width = pet.deskRect.width
            for expanded in [true, false] {
                tm.expanded = expanded
                let card = NSHostingView(rootView: TodoCard(m: tm))
                let ch = card.fittingSize.height
                let d = pet.deskRect
                let width = max(pet.bounds.width, tm.width)
                let comp = NSView(frame: NSRect(x: 0, y: 0, width: width, height: d.maxY + ch))
                let petCopy = pet
                petCopy.frame.origin = NSPoint(x: (width - pet.bounds.width) / 2, y: ch - (pet.bounds.height - d.maxY))
                card.frame = NSRect(x: petCopy.frame.minX + d.midX - tm.width / 2, y: 0, width: tm.width, height: ch)
                comp.addSubview(petCopy)
                comp.addSubview(card)
                for (name, look) in [("light", NSAppearance.Name.aqua), ("dark", .darkAqua)] {
                    comp.appearance = NSAppearance(named: look)
                    comp.layoutSubtreeIfNeeded()
                    save(comp, to: out.appendingPathComponent("todo-\(expanded ? "open" : "closed")-\(name).png"), background: true)
                }
                petCopy.removeFromSuperview()
            }
        }
        exit(0)
    }

    /// 按视网膜屏 2 倍像素出图，和真实屏幕上看到的一致
    static func save(_ v: NSView, to url: URL, background: Bool) {
        guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(v.bounds.width * 2), pixelsHigh: Int(v.bounds.height * 2),
                                         bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                         colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0) else { return }
        rep.size = v.bounds.size
        if background, let ctx = NSGraphicsContext(bitmapImageRep: rep) {
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = ctx
            (v.effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? NSColor(white: 0.15, alpha: 1) : NSColor(srgbRed: 0.62, green: 0.75, blue: 0.9, alpha: 1)).setFill()
            v.bounds.fill()
            NSGraphicsContext.restoreGraphicsState()
        }
        v.cacheDisplay(in: v.bounds, to: rep)
        try? rep.representation(using: .png, properties: [:])?.write(to: url)
    }
}
