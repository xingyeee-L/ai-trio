import SwiftUI

/// 点小人或菜单栏弹出的小面板：每个 AI 一行 + 最近 3 条派活
final class PanelModel: ObservableObject {
    @Published var snap: Snapshot?
    @Published var online = true
    var openFull: () -> Void = {}
    var quit: () -> Void = {}
}

private let agentColor: [Who: Color] = [
    .gemini: Color(red: 0.42, green: 0.36, blue: 1),
    .claude: Color(red: 0.94, green: 0.48, blue: 0.16),
    .codex: Color(red: 0.1, green: 0.64, blue: 0.5),
]

private func meterColor(_ u: Double) -> Color {
    u >= 90 ? Color(red: 0.85, green: 0.26, blue: 0.29) : u >= 70 ? Color(red: 0.9, green: 0.62, blue: 0.1) : Color(red: 0.18, green: 0.64, blue: 0.42)
}

private func windowName(_ m: Int?) -> String {
    guard let m else { return "额度" }
    if m % 10080 == 0 { return m == 10080 ? "本周" : "\(m / 10080) 周" }
    if m % 1440 == 0 { return m == 1440 ? "今天" : "\(m / 1440) 天" }
    if m % 60 == 0 { return "\(m / 60) 小时" }
    return "\(m) 分钟"
}

struct Meter: View {
    let w: Window
    var body: some View {
        let u = max(0, min(100, w.used_percent ?? 0))
        HStack(spacing: 6) {
            Text(windowName(w.window_minutes)).frame(width: 40, alignment: .leading)
            GeometryReader { g in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.secondary.opacity(0.2))
                    Capsule().fill(meterColor(u)).frame(width: max(3, g.size.width * u / 100))
                }
            }.frame(height: 6)
            Text("\(Int(u.rounded()))%").monospacedDigit().frame(width: 34, alignment: .trailing)
        }
        .font(.system(size: 11))
        .foregroundStyle(.secondary)
        .help(untilText(w.resets_at))
    }
}

struct AgentRow: View {
    let who: Who
    let a: Agent?
    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 8) {
                Circle().fill(agentColor[who]!).frame(width: 9, height: 9)
                Text(who.name).font(.system(size: 13, weight: .bold))
                Text(stateName[a?.state ?? "rest"] ?? "").font(.system(size: 12)).foregroundStyle(a?.state == "err" ? .red : .secondary)
                Spacer()
                Text("今天 \(fmtTokens(a?.today?.tokens)) token").font(.system(size: 12)).monospacedDigit().foregroundStyle(.secondary)
            }
            if let q = a?.quota, q.primary != nil || q.secondary != nil {
                if let p = q.primary { Meter(w: p) }
                if let s = q.secondary { Meter(w: s) }
            } else {
                Text("额度：\(a?.quota_note ?? "看不到")").font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 6)
    }
}

struct PanelView: View {
    @ObservedObject var m: PanelModel
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if !m.online {
                Text("看板服务没连上，正在重新启动…").font(.system(size: 12)).foregroundStyle(.red).padding(.bottom, 6)
            }
            ForEach(Who.allCases, id: \.self) { w in
                AgentRow(who: w, a: m.snap?.agents[w.rawValue])
                if w != .codex { Divider() }
            }
            let feed = Array((m.snap?.feed ?? []).prefix(3))
            if !feed.isEmpty {
                Divider().padding(.vertical, 4)
                Text("最近派活").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary).padding(.bottom, 2)
                ForEach(feed) { r in
                    HStack(spacing: 6) {
                        Text(hm(r.started)).monospacedDigit().foregroundStyle(.secondary)
                        Text(Who(rawValue: r.agent)?.name ?? r.agent).fontWeight(.semibold)
                        Text(r.task ?? "").lineLimit(1).truncationMode(.tail)
                        Spacer(minLength: 4)
                        Text(["running": "进行中", "ok": "完成", "fail": "失败", "interrupted": "中断"][r.status] ?? r.status)
                            .foregroundStyle(r.status == "fail" ? .red : r.status == "running" ? .orange : .secondary)
                    }
                    .font(.system(size: 11))
                    .padding(.vertical, 1)
                }
            }
            Divider().padding(.vertical, 6)
            HStack {
                Button("完整面板") { m.openFull() }
                Spacer()
                Button("退出桌宠") { m.quit() }
            }
            .font(.system(size: 12))
            .buttonStyle(.link)
        }
        .padding(14)
        .frame(width: 320)
    }
}
