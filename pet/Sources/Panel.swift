import SwiftUI

/// 点小人或菜单栏弹出的小面板：每个 AI 一行 + 最近 3 条派活
final class PanelModel: ObservableObject {
    @Published var snap: Snapshot?
    @Published var online = true
    var openFull: () -> Void = {}
    var quit: () -> Void = {}
}

private func meterColor(_ u: Double) -> Color {
    u >= 90 ? Pix.red : u >= 70 ? Color(red: 0.9, green: 0.55, blue: 0.1) : Pix.check
}

private func windowName(_ m: Int?) -> String {
    guard let m else { return "额度" }
    if m % 10080 == 0 { return m == 10080 ? "本周" : "\(m / 10080) 周" }
    if m % 1440 == 0 { return m == 1440 ? "今天" : "\(m / 1440) 天" }
    if m % 60 == 0 { return "\(m / 60) 小时" }
    return "\(m) 分钟"
}

/// 像素额度条：墨色描边、方角，按百分比填色
struct Meter: View {
    let w: Window
    var body: some View {
        let u = max(0, min(100, w.used_percent ?? 0))
        HStack(spacing: 8) {
            Text(windowName(w.window_minutes)).frame(width: 50, alignment: .leading)
            GeometryReader { g in
                ZStack(alignment: .leading) {
                    Rectangle().fill(Color.white)
                    Rectangle().fill(meterColor(u)).frame(width: max(2, (g.size.width - 4) * u / 100)).padding(2)
                }
                .overlay(Rectangle().strokeBorder(Pix.ink, lineWidth: 2))
            }
            .frame(height: 12)
            Text("\(Int(u.rounded()))%").monospacedDigit().frame(width: 42, alignment: .trailing)
        }
        .font(Pix.font(13))
        .foregroundStyle(Pix.faded)
        .help(untilText(w.resets_at))
    }
}

struct AgentRow: View {
    let who: Who
    let a: Agent?
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Rectangle().fill(Pix.agent[who.rawValue]!).frame(width: 10, height: 10)
                    .overlay(Rectangle().strokeBorder(Pix.ink, lineWidth: 2))
                Text(who.name).font(Pix.font(16, .heavy)).foregroundStyle(Pix.ink)
                Text(stateName[a?.state ?? "rest"] ?? "").font(Pix.font(13)).foregroundStyle(a?.state == "err" ? Pix.red : Pix.faded)
                Spacer()
                Text("今天 \(fmtTokens(a?.today?.tokens)) token").font(Pix.font(13)).monospacedDigit().foregroundStyle(Pix.faded)
            }
            if let q = a?.quota, q.primary != nil || q.secondary != nil {
                if let p = q.primary { Meter(w: p) }
                if let s = q.secondary { Meter(w: s) }
            } else {
                Text("额度：\(a?.quota_note ?? "看不到")").font(Pix.font(13)).foregroundStyle(Pix.faded)
            }
        }
        .padding(.vertical, 8)
    }
}

/// 像素虚线分隔
struct PixDashes: View {
    var body: some View {
        GeometryReader { g in
            Path { p in
                var x: CGFloat = 0
                while x < g.size.width { p.addRect(CGRect(x: x, y: 0, width: 6, height: 2)); x += 10 }
            }
            .fill(Pix.faded.opacity(0.5))
        }
        .frame(height: 2)
    }
}

/// 点小人或菜单栏弹出的小面板：和桌板、待办看板同一套像素风——纸上写三家额度，底下一条木板放按钮
struct PanelView: View {
    @ObservedObject var m: PanelModel
    var body: some View {
        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 0) {
                if !m.online {
                    Text("看板服务没连上，正在重新启动…").font(Pix.font(13)).foregroundStyle(Pix.red).padding(.bottom, 6)
                }
                ForEach(Who.allCases, id: \.self) { w in
                    AgentRow(who: w, a: m.snap?.agents[w.rawValue])
                    if w != .codex { PixDashes() }
                }
                let feed = Array((m.snap?.feed ?? []).prefix(3))
                if !feed.isEmpty {
                    PixDashes().padding(.vertical, 6)
                    Text("最近派活").font(Pix.font(13, .heavy)).foregroundStyle(Pix.faded).padding(.bottom, 3)
                    ForEach(feed) { r in
                        HStack(spacing: 6) {
                            Text(hm(r.started)).monospacedDigit().foregroundStyle(Pix.faded)
                            Text(Who(rawValue: r.agent)?.name ?? r.agent).fontWeight(.heavy).foregroundStyle(Pix.ink)
                            Text(r.task ?? "").lineLimit(1).truncationMode(.tail).foregroundStyle(Pix.ink)
                            Spacer(minLength: 4)
                            Text(["running": "进行中", "ok": "完成", "fail": "失败", "interrupted": "中断"][r.status] ?? r.status)
                                .foregroundStyle(r.status == "fail" ? Pix.red : r.status == "running" ? Color(red: 0.85, green: 0.45, blue: 0.05) : Pix.faded)
                        }
                        .font(Pix.font(13))
                        .padding(.vertical, 2)
                    }
                }
            }
            .padding(14)
            .background(Pix.paper)
            Rectangle().fill(Pix.outline).frame(height: 3)
            HStack {
                PixButton(title: "完整面板", px: 4) { m.openFull() }
                Spacer()
                PixButton(title: "退出桌宠", px: 4) { m.quit() }
            }
            .padding(.horizontal, 14).padding(.vertical, 8)
            .background(Pix.wood)
        }
        .frame(width: 380)
    }
}
