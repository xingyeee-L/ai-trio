import Foundation

// 看板服务 /api/snapshot 的数据（只取桌宠用得到的字段，其余忽略）
struct Snapshot: Decodable {
    var agents: [String: Agent]
    var feed: [FeedItem]?
}

struct Agent: Decodable {
    var state: String
    var task: String?
    var detail: String?
    var running: Int?
    var model: String?
    var today: Today?
    var quota: Quota?
    var quota_note: String?
    var say: Say?
}

/// 最近一句回复（看板服务已挑好第一句、截短）
struct Say: Decodable {
    var at: String
    var text: String
}

struct Today: Decodable {
    var tokens: Int?
    var cache_read: Int?
    var calls: Int?
}

struct Quota: Decodable {
    var plan: String?
    var primary: Window?
    var secondary: Window?
}

struct Window: Decodable {
    var used_percent: Double?
    var window_minutes: Int?
    var resets_at: String?
}

struct FeedItem: Decodable, Identifiable {
    var run_id: String
    var agent: String
    var task: String?
    var status: String
    var started: String?
    var duration_ms: Int?
    var tokens: Int?
    var id: String { run_id }
}

enum Who: String, CaseIterable {
    case gemini, claude, codex
    var name: String { ["gemini": "Gemini", "claude": "Claude", "codex": "Codex"][rawValue]! }
    var role: String { ["gemini": "顾问", "claude": "总指挥", "codex": "工程师"][rawValue]! }
}

let stateName = ["work": "干活中", "wait": "等你回复", "done": "刚做完", "err": "出错了", "rest": "休息"]

func fmtTokens(_ n: Int?) -> String {
    guard let n else { return "—" }
    if n >= 100_000_000 { return String(format: "%.1f亿", Double(n) / 1e8) }
    if n >= 10_000 { return String(format: "%.1f万", Double(n) / 1e4) }
    return String(n)
}

private let isoFull: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return f
}()
private let isoPlain = ISO8601DateFormatter()

func parseISO(_ s: String?) -> Date? {
    guard let s else { return nil }
    return isoFull.date(from: s) ?? isoPlain.date(from: s)
}

func untilText(_ s: String?) -> String {
    guard let d = parseISO(s) else { return "" }
    let sec = d.timeIntervalSinceNow
    if sec <= 0 { return "即将重置" }
    if sec < 3600 { return "\(Int((sec / 60).rounded(.up))) 分钟后重置" }
    if sec < 86400 { return "\(Int((sec / 3600).rounded())) 小时后重置" }
    return "\(Int((sec / 86400).rounded())) 天后重置"
}

func hm(_ s: String?) -> String {
    guard let d = parseISO(s) else { return "" }
    let f = DateFormatter()
    f.dateFormat = "HH:mm"
    return f.string(from: d)
}

/// 每秒向本机看板服务取一次快照；服务没起来时自动用 ai-dash 拉起。
final class Feed {
    var onUpdate: ((Snapshot?) -> Void)?
    let url = URL(string: "http://127.0.0.1:\(ProcessInfo.processInfo.environment["AIDASH_PORT"] ?? "8765")/api/snapshot")!
    private var timer: Timer?
    private var failSince: Date?
    private var lastStartTry = Date.distantPast
    private let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.timeoutIntervalForRequest = 3
        c.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: c)
    }()

    func start() {
        tick()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.tick() }
    }

    private func tick() {
        session.dataTask(with: url) { [weak self] data, resp, _ in
            var snap: Snapshot?
            if let data, (resp as? HTTPURLResponse)?.statusCode == 200 {
                snap = try? JSONDecoder().decode(Snapshot.self, from: data)
            }
            DispatchQueue.main.async { self?.handle(snap) }
        }.resume()
    }

    private func handle(_ snap: Snapshot?) {
        if snap != nil {
            failSince = nil
        } else {
            if failSince == nil { failSince = Date() }
            // 连续 3 秒取不到、且 30 秒内没试过，就拉起看板服务
            if Date().timeIntervalSince(failSince!) > 3, Date().timeIntervalSince(lastStartTry) > 30 {
                lastStartTry = Date()
                startServer()
            }
        }
        onUpdate?(snap)
    }

    private func startServer() {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/zsh")
        // 用登录 shell，才能拿到用户平时的 PATH（python3、agy 都在里面）
        p.arguments = ["-lc", "\"$HOME/ai-workflow/bin/ai-dash\" start"]
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try? p.run()
    }
}
