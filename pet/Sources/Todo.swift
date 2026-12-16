import AppKit
import SwiftUI

// 桌宠下方的待办清单：自己加任务、看最近 AI 在推进的项目、让 AI 总结并补上规划任务。
// 数据都在看板服务那边（/api/todos），这里只负责显示和发操作。

struct TodoItem: Decodable, Identifiable, Equatable {
    var id: String
    var text: String
    var done: Bool
    var source: String?
    var project: String?
}

struct TodoProject: Decodable, Identifiable, Equatable {
    var key: String
    var name: String
    var agents: [String]
    var last: String?
    var last_active: String?
    var summary: String?
    var id: String { key }
}

struct TodoView: Decodable, Equatable {
    var items: [TodoItem]
    var projects: [TodoProject]
    var planning: Bool
    var plan_error: String?
}

final class TodoModel: ObservableObject {
    @Published var data: TodoView?
    @Published var expanded = UserDefaults.standard.object(forKey: "todoExpanded") as? Bool ?? true {
        didSet { if persist { UserDefaults.standard.set(expanded, forKey: "todoExpanded") } }
    }
    /// 离屏出图时为 false：画收起的样子不能改掉真实桌宠的设置
    var persist = true
    @Published var draft = ""
    /// 跟桌宠的像素单位、桌板宽度保持一致（桌宠缩放时一起变）
    @Published var pu: CGFloat = 4
    @Published var width: CGFloat = 300
    @Published var error: String?
    var onLayout: () -> Void = {}
    var focusInput: () -> Void = {}

    private let base = "http://127.0.0.1:\(ProcessInfo.processInfo.environment["AIDASH_PORT"] ?? "8765")/api/todos"
    private var timer: Timer?
    private let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.timeoutIntervalForRequest = 5
        c.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: c)
    }()

    var open: [TodoItem] { (data?.items ?? []).filter { !$0.done } }

    func start() {
        refresh()
        // 展开时 2 秒刷新一次（AI 规划完会自动出现），收起时 10 秒一次只为更新数字
        timer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] t in
            guard let self else { return }
            if self.expanded || self.data?.planning == true || Int(t.fireDate.timeIntervalSince1970) % 10 < 2 { self.refresh() }
        }
    }

    func refresh() {
        guard let url = URL(string: base) else { return }
        session.dataTask(with: url) { [weak self] data, resp, _ in
            let v = (resp as? HTTPURLResponse)?.statusCode == 200 ? data.flatMap { try? JSONDecoder().decode(TodoView.self, from: $0) } : nil
            DispatchQueue.main.async { if let v { self?.apply(v) } }
        }.resume()
    }

    private func apply(_ v: TodoView) {
        guard v != data else { return }
        data = v
        DispatchQueue.main.async { self.onLayout() }
    }

    /// done 在请求成功时调用（新增任务时用来清空输入框，失败就保留用户打的字）
    private var adding: String?

    func send(_ body: [String: Any], always: (() -> Void)? = nil, done: (() -> Void)? = nil) {
        guard let url = URL(string: base), let json = try? JSONSerialization.data(withJSONObject: body) else { always?(); return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("1", forHTTPHeaderField: "X-AI-Trio")
        req.httpBody = json
        session.dataTask(with: req) { [weak self] data, resp, err in
            let code = (resp as? HTTPURLResponse)?.statusCode
            let v = code == 200 ? data.flatMap { try? JSONDecoder().decode(TodoView.self, from: $0) } : nil
            let msg = (data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any])?["error"] as? String
            DispatchQueue.main.async {
                always?()
                if let v { self?.error = nil; self?.apply(v); done?() }
                else { self?.error = msg ?? (err != nil ? "看板服务没连上" : "没成功，请再试一次") }
            }
        }.resume()
    }

    func add() {
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        if text.count > 200 { error = "一条最多 200 字，现在 \(text.count) 字"; return }
        guard adding != text else { return }  // 上一次回车还没回复，别重复加
        adding = text
        send(["action": "add", "text": text], always: { [weak self] in self?.adding = nil }) { [weak self] in
            if self?.draft.trimmingCharacters(in: .whitespacesAndNewlines) == text { self?.draft = "" }
        }
    }

    func toggleExpanded() {
        expanded.toggle()
        if expanded { refresh() }
        DispatchQueue.main.async { self.onLayout() }
    }
}

// 和桌宠小桌同一套像素配色：深棕描边、木板、漫画气泡的纸色和墨色
enum Pix {
    static let outline = Color(red: 0.24, green: 0.15, blue: 0.1)
    static let top = Color(red: 0.78, green: 0.53, blue: 0.33)
    static let wood = Color(red: 0.6, green: 0.38, blue: 0.23)
    static let grain = Color(red: 0.52, green: 0.32, blue: 0.19)
    static let paper = Color(red: 1, green: 0.96, blue: 0.86)
    static let ink = Color(red: 0.1, green: 0.1, blue: 0.2)
    static let faded = Color(red: 0.45, green: 0.4, blue: 0.38)
    static let check = Color(red: 0.18, green: 0.64, blue: 0.42)
    static let red = Color(red: 0.78, green: 0.16, blue: 0.2)
    /// 桌宠各处共用的字号：正文 14，次要 13，小字 12，标题 16
    static func font(_ size: CGFloat, _ weight: Font.Weight = .semibold) -> Font { .system(size: size, weight: weight) }
    static let agent: [String: Color] = [
        "gemini": Color(red: 0.42, green: 0.36, blue: 1),
        "claude": Color(red: 0.94, green: 0.48, blue: 0.16),
        "codex": Color(red: 0.1, green: 0.64, blue: 0.5),
    ]
}

private func ago(_ s: String?) -> String {
    guard let d = parseISO(s) else { return "" }
    let sec = -d.timeIntervalSinceNow
    if sec < 3600 { return "\(max(1, Int(sec / 60))) 分钟前" }
    if sec < 86400 { return "\(Int(sec / 3600)) 小时前" }
    return "\(Int(sec / 86400)) 天前"
}

/// 像素小方块（复选框、成员色点）
struct PixBox: View {
    let px: CGFloat
    var fill: Color = Pix.paper
    var on = false
    var body: some View {
        let size = max(px * 3.75, 12)  // 小人缩得再小，复选框也要点得中
        ZStack {
            Rectangle().fill(Pix.ink)
            Rectangle().fill(fill).padding(max(px / 2, 1.5))
            if on {  // 像素对勾
                Path { p in
                    let u = size / 5
                    p.addRect(CGRect(x: u, y: u * 2, width: u, height: u))
                    p.addRect(CGRect(x: u * 2, y: u * 3, width: u, height: u))
                    p.addRect(CGRect(x: u * 3, y: u * 2, width: u, height: u))
                    p.addRect(CGRect(x: u * 4, y: u, width: u, height: u))
                }
                .fill(Color.white)
            }
        }
        .frame(width: size, height: size)
    }
}

/// 木板上的像素按钮
struct PixButton: View {
    let title: String
    let px: CGFloat
    let action: () -> Void
    @State private var hover = false
    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 13, weight: .heavy))
                .foregroundStyle(Pix.ink)
                .padding(.horizontal, 6).padding(.vertical, 2)
                .background(hover ? Pix.paper : Pix.top)
                .overlay(Rectangle().strokeBorder(Pix.outline, lineWidth: px / 2))
                .offset(y: hover ? -1 : 0)
        }
        .buttonStyle(.plain)
        .onHover { hover = $0 }
    }
}

struct TodoRow: View {
    let item: TodoItem
    let m: TodoModel
    @State private var hover = false
    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Button { m.send(["action": "toggle", "id": item.id]) } label: {
                PixBox(px: m.pu, fill: item.done ? Pix.check : Pix.paper, on: item.done)
            }
            .buttonStyle(.plain)
            .padding(.top, 1)
            .help(item.done ? "标回没做完" : "标为做完")
            Text(item.text)
                .font(.system(size: 14, weight: .semibold))
                .strikethrough(item.done)
                .foregroundStyle(item.done ? Pix.faded : Pix.ink)
                .lineLimit(2)
                .fixedSize(horizontal: false, vertical: true)
                .help(item.source == "ai" ? "AI 规划补上的" : "")
            Spacer(minLength: 2)
            Button { m.send(["action": "delete", "id": item.id]) } label: {
                Text("✕").font(.system(size: 12, weight: .heavy)).foregroundStyle(Pix.red)
            }
            .buttonStyle(.plain)
            .opacity(hover ? 1 : 0)
            .help("删掉这条")
        }
        .padding(.vertical, 2)
        .contentShape(Rectangle())
        .onHover { hover = $0 }
    }
}

/// 桌板下挂着的像素看板：上面一条木板当标题栏，下面一张纸写待办
struct TodoCard: View {
    @ObservedObject var m: TodoModel
    @FocusState private var typing: Bool

    var body: some View {
        let px = m.pu
        VStack(spacing: 0) {
            header.padding(.horizontal, px * 3).padding(.vertical, px * 1.5)
                .frame(maxWidth: .infinity)
                .background(woodBand(px))
            if m.expanded {
                Rectangle().fill(Pix.outline).frame(height: px)
                content.padding(px * 3)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Pix.paper)
            }
        }
        // 左右和底边描深棕色边；顶边不描，直接接在桌板的底边上，看起来是一整块
        .padding([.horizontal, .bottom], px)
        .background(Pix.outline)
        .frame(width: m.width)
        .onAppear { m.focusInput = { typing = true } }
    }

    /// 木板：正面木色，隔一段一道木纹
    private func woodBand(_ px: CGFloat) -> some View {
        GeometryReader { g in
            ZStack(alignment: .topLeading) {
                Pix.wood
                ForEach(0..<max(0, Int((g.size.width - px * 12) / (px * 14)) + 1), id: \.self) { i in
                    Rectangle().fill(Pix.grain)
                        .frame(width: px * 4, height: px)
                        .offset(x: px * 6 + CGFloat(i) * px * 14, y: g.size.height - px * 2)
                }
            }
        }
    }

    private var header: some View {
        HStack(spacing: 6) {
            Button(action: m.toggleExpanded) {
                HStack(spacing: 5) {
                    Text(m.expanded ? "▾" : "▸").font(.system(size: 13, weight: .heavy))
                    Text("待办").font(.system(size: 16, weight: .heavy))
                    if !m.open.isEmpty {
                        Text("\(m.open.count)").font(.system(size: 13, weight: .heavy)).monospacedDigit()
                            .foregroundStyle(Pix.ink)
                            .padding(.horizontal, 4)
                            .background(Pix.paper)
                            .overlay(Rectangle().strokeBorder(Pix.outline, lineWidth: m.pu / 2))
                    }
                }
                .foregroundStyle(Pix.paper)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            Spacer()
            if m.expanded {
                if m.data?.planning == true {
                    Text("AI 规划中…").font(.system(size: 13, weight: .heavy)).foregroundStyle(Pix.paper)
                } else if m.data != nil {
                    PixButton(title: "✦ AI 规划", px: m.pu) { m.send(["action": "plan"]) }
                        .help("让 Gemini 总结最近的项目，补上接下来该做的任务")
                }
            }
        }
    }

    private func dashes(_ px: CGFloat) -> some View {
        GeometryReader { g in
            Path { p in
                var x: CGFloat = 0
                while x < g.size.width { p.addRect(CGRect(x: x, y: 0, width: px * 2, height: px / 2)); x += px * 4 }
            }
            .fill(Pix.faded.opacity(0.6))
        }
        .frame(height: px / 2)
    }

    @ViewBuilder private var content: some View {
        let px = m.pu
        VStack(alignment: .leading, spacing: 0) {
            if m.data == nil {
                Text("看板服务没连上").font(.system(size: 13, weight: .semibold)).foregroundStyle(Pix.red).padding(.bottom, 4)
            }
            TextField("", text: $m.draft, prompt: Text("添加任务，回车确认").foregroundColor(Pix.faded))
                .textFieldStyle(.plain)
                .font(.system(size: 14, weight: .semibold))
                .foregroundStyle(Pix.ink)
                .padding(.horizontal, 6).padding(.vertical, 4)
                .background(Color.white)
                .overlay(Rectangle().strokeBorder(Pix.ink, lineWidth: px / 2))
                .focused($typing)
                .onSubmit { m.add() }
            if let e = m.error ?? m.data?.plan_error {
                Text(e).font(.system(size: 13, weight: .semibold)).foregroundStyle(Pix.red).padding(.top, 4)
            }
            let items = m.data?.items ?? []
            if !items.isEmpty {
                ScrollView {
                    VStack(alignment: .leading, spacing: 2) {
                        // 按项目分组，项目名只写一次；做完的统一放到最后
                        ForEach(groups(items.filter { !$0.done }), id: \.0) { name, list in
                            if !name.isEmpty { groupTitle(name) }
                            ForEach(list) { TodoRow(item: $0, m: m) }
                        }
                        let done = items.filter(\.done)
                        if !done.isEmpty {
                            HStack {
                                groupTitle("已完成 \(done.count)")
                                Spacer()
                                Button { m.send(["action": "clear_done"]) } label: {
                                    Text("清掉").font(.system(size: 12, weight: .bold)).underline().foregroundStyle(Pix.faded)
                                }
                                .buttonStyle(.plain).padding(.top, 6)
                            }
                            ForEach(done) { TodoRow(item: $0, m: m) }
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 260)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 4)
            }
            let projects = m.data?.projects ?? []
            if !projects.isEmpty {
                dashes(px).padding(.top, 8)
                groupTitle("最近在推进").padding(.bottom, 2)
                ForEach(projects.prefix(3)) { p in
                    HStack(spacing: 4) {
                        ForEach(p.agents, id: \.self) { a in
                            Rectangle().fill(Pix.agent[a] ?? .gray).frame(width: px * 1.5, height: px * 1.5)
                        }
                        Text(p.name).font(.system(size: 13, weight: .bold)).foregroundStyle(Pix.ink).lineLimit(1)
                        Spacer(minLength: 4)
                        Text(ago(p.last_active)).font(.system(size: 12, weight: .semibold)).foregroundStyle(Pix.faded)
                    }
                    .padding(.vertical, 1)
                    .help(p.summary ?? p.last ?? "")
                }
            }
        }
    }

    private func groupTitle(_ name: String) -> some View {
        Text(name).font(.system(size: 12, weight: .heavy)).foregroundStyle(Pix.faded).lineLimit(1).padding(.top, 6)
    }

    /// 没有项目的放最前面，其余按第一次出现的顺序
    private func groups(_ items: [TodoItem]) -> [(String, [TodoItem])] {
        var order: [String] = [], map: [String: [TodoItem]] = [:]
        for i in items {
            let k = i.project ?? ""
            if map[k] == nil { order.append(k) }
            map[k, default: []].append(i)
        }
        order.sort { $0.isEmpty && !$1.isEmpty }
        return order.map { ($0, map[$0]!) }
    }
}

/// 能接收键盘输入的悬浮窗（不抢走当前程序的焦点）
final class TodoPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect { frameRect }
    override var canBecomeMain: Bool { false }
}
