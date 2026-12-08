// Warden menu bar app: the memory and CPU of Claude Code sessions and of
// everything they start, from `warden top --json`. Build: scripts/build-app.sh.
//
// While the panel is closed, the menu bar label reads the last line of the
// agent's samples.jsonl (written every 30 s), so it costs nothing. While the
// panel is open, it runs warden every few seconds.

import AppKit
import ServiceManagement
import SwiftUI

// MARK: - Data from warden

struct WProc: Decodable, Identifiable {
    let pid: Int
    let ppid: Int
    let name: String
    let desc: String
    let mem_mb: Int
    let cpu: Double
    let age_s: Int
    let nice: Int
    let cwd: String?
    let kind: String?
    var id: Int { pid }
}

struct WSession: Decodable, Identifiable {
    let pid: Int
    let title: String
    let cwd: String?
    let idle_s: Double?
    let archived: Bool
    let idle: Bool
    let runaway: Bool
    let mem_mb: Int
    let cpu: Double
    let procs: [WProc]
    var id: Int { pid }
}

struct WLeftover: Decodable, Identifiable {
    let tier: String
    let reason: String
    let root_pid: Int
    let mem_mb: Int
    let cpu: Double
    let age_s: Int
    let owner_pid: Int?
    let owner_title: String?
    let cwd: String?
    let command: String
    let procs: [WProc]
    var id: Int { root_pid }
}

struct WSystem: Decodable {
    let mem_total_mb: Int
    let free_pct: Int
    var used_mb: Int? = nil
    var cached_mb: Int? = nil
    let level: Int
    let swap_mb: Int
    let compressed_mb: Int
    let load: [Double]
    let ncpu: Int
    let cpu_sum: Double?
}

struct WCount: Decodable {
    let count: Int
    let mem_mb: Int
}

struct WOther: Decodable, Identifiable {
    let name: String
    let procs: Int
    let mem_mb: Int
    let cpu: Double
    var id: String { name }
}

struct WRCServer: Decodable, Identifiable {
    let path: String
    let tag: String
    let configured: Bool
    let pid: Int?
    let mem_mb: Int
    let age_s: Int
    let sessions: Int
    let name: String?
    var id: String { path }
}

struct WUsageWindow: Decodable, Identifiable {
    let id: String
    let label: String
    let used: Double
    let resets_at: Double?
    let expired: Bool
}

struct WUsage: Decodable {
    let ts: Double
    let age_s: Int
    let windows: [WUsageWindow]
}

struct WStatus: Decodable {
    let ts: Int
    let system: WSystem
    let sessions: [WSession]
    let rc_servers: WCount
    let rc_list: [WRCServer]?
    let usage: WUsage?
    /// Per-core busy fractions; only in test fixtures, for --render.
    let cores: [Double]?
    let leftovers: [WLeftover]
    let others: [WOther]
}

/// One line of samples.jsonl, enough for the menu bar label.
struct WSample: Decodable {
    let ts: Int
    let free: Int
    let level: Int
    let sessions_mb: Int?
    let sessions: Int?
}

// MARK: - Formatting

func mem(_ mb: Int) -> String {
    mb >= 973 ? String(format: "%.1f GB", Double(mb) / 1024) : "\(mb) MB"
}

func shortMem(_ mb: Int) -> String {
    mb >= 10240 ? "\(mb / 1024)G" : mb >= 973 ? String(format: "%.1fG", Double(mb) / 1024) : "\(mb)M"
}

func dur(_ s: Double?) -> String {
    guard let s = s else { return "–" }
    let n = Int(s)
    if n < 3600 { return "\(n / 60)m" }
    if n < 86400 { return "\(n / 3600)h\(String(format: "%02d", n % 3600 / 60))m" }
    return "\(n / 86400)d\(String(format: "%02d", n % 86400 / 3600))h"
}

/// %cpu (100 = one core) as a share of the whole Mac.
func macPct(_ cpu: Double, _ ncpu: Int) -> String {
    let v = cpu / Double(max(ncpu, 1))
    return v < 0.05 ? "0%" : v < 10 ? String(format: "%.1f%%", v) : String(format: "%.0f%%", v)
}

/// %cpu as cores: 213% is 2.1 cores.
func coresText(_ cpu: Double) -> String {
    cpu < 5 ? "idle" : String(format: "%.1f cores", cpu / 100)
}

let sessionPalette: [Color] = [
    Color(red: 0.30, green: 0.55, blue: 1.00), Color(red: 0.94, green: 0.63, blue: 0.31),
    Color(red: 0.24, green: 0.78, blue: 0.71), Color(red: 0.65, green: 0.55, blue: 0.98),
    Color(red: 0.93, green: 0.45, blue: 0.62), Color(red: 0.80, green: 0.78, blue: 0.30),
]
let otherAppsColor = Color(red: 0.56, green: 0.56, blue: 0.60)

enum SortKey: String { case name, cpu, mem }

/// Per-core busy fraction from the kernel's tick counters, between two calls.
final class CPUSampler {
    private var prev: [UInt32] = []

    func sample() -> [Double]? {
        var count: natural_t = 0
        var info: processor_info_array_t?
        var infoCount: mach_msg_type_number_t = 0
        guard host_processor_info(mach_host_self(), PROCESSOR_CPU_LOAD_INFO, &count, &info, &infoCount) == KERN_SUCCESS,
              let info = info else { return nil }
        defer {
            vm_deallocate(mach_task_self_, vm_address_t(UInt(bitPattern: info)),
                          vm_size_t(Int(infoCount) * MemoryLayout<integer_t>.stride))
        }
        let cur = (0..<Int(infoCount)).map { UInt32(bitPattern: info[$0]) }
        defer { prev = cur }
        guard prev.count == cur.count else { return nil }
        let n = Int(CPU_STATE_MAX)
        return (0..<Int(count)).map { c in
            let d = { (state: Int32) -> Double in Double(cur[c * n + Int(state)] &- self.prev[c * n + Int(state)]) }
            let busy = d(CPU_STATE_USER) + d(CPU_STATE_SYSTEM) + d(CPU_STATE_NICE)
            let total = busy + d(CPU_STATE_IDLE)
            return total > 0 ? busy / total : 0
        }
    }
}

func levelName(_ l: Int) -> String {
    l >= 4 ? "critical" : l >= 2 ? "warn" : "normal"
}

func home(_ path: String?) -> String {
    guard let p = path else { return "?" }
    return p.replacingOccurrences(of: NSHomeDirectory(), with: "~")
}

// MARK: - Store

struct PendingAction {
    let title: String
    let message: String
    let button: String
    let run: () -> Void
}

@MainActor
final class Store: ObservableObject {
    @Published var status: WStatus?
    @Published var sample: WSample?
    @Published var error: String?
    @Published var notice: String?
    @Published var busy = false
    @Published var updated: Date?
    @Published var pending: PendingAction?
    @Published var expanded: Set<Int> = []
    @Published var coreLoad: [Double] = []
    @Published var sortKey: SortKey = SortKey(rawValue: UserDefaults.standard.string(forKey: "sort.key") ?? "") ?? .mem {
        didSet { UserDefaults.standard.set(sortKey.rawValue, forKey: "sort.key") }
    }
    @Published var sortAsc: Bool = UserDefaults.standard.bool(forKey: "sort.asc") {
        didSet { UserDefaults.standard.set(sortAsc, forKey: "sort.asc") }
    }
    let sampler = CPUSampler()

    /// Click on a column: the same column flips the order; another starts at
    /// A–Z for names and largest first for numbers.
    func sort(by key: SortKey) {
        if key == sortKey { sortAsc.toggle() } else { sortKey = key; sortAsc = key == .name }
    }

    func ordered<T>(_ items: [T], name: (T) -> String, cpu: (T) -> Double, mem: (T) -> Int) -> [T] {
        let asc = sortAsc
        switch sortKey {
        case .name:
            return items.sorted { let o = name($0).localizedCaseInsensitiveCompare(name($1)); return asc ? o == .orderedAscending : o == .orderedDescending }
        case .cpu:
            return items.sorted { asc ? cpu($0) < cpu($1) : cpu($0) > cpu($1) }
        case .mem:
            return items.sorted { asc ? mem($0) < mem($1) : mem($0) > mem($1) }
        }
    }
    /// Views that are on screen now ("menu", "window"); warden polls while any is.
    private(set) var viewers: Set<String> = []
    /// Opens (or brings forward) the standalone window; set by a SwiftUI view.
    var openMain: (() -> Void)?
    static let shared = Store()
    private var timer: Timer?
    let script: String
    let samplesPath = NSHomeDirectory() + "/Library/Logs/warden/samples.jsonl"

    /// false for --render: show the given data and never run warden.
    let live: Bool

    init(polling: Bool = true) {
        script = Store.findScript()
        live = polling
        if polling { schedule() }
    }

    static func findScript() -> String {
        let link = NSHomeDirectory() + "/.local/bin/warden"
        if let dest = try? FileManager.default.destinationOfSymbolicLink(atPath: link) {
            return dest
        }
        // The copy inside the app bundle (Contents/Resources/warden.py).
        return Bundle.main.path(forResource: "warden", ofType: "py") ?? "warden.py"
    }

    var polling: Bool { !viewers.isEmpty }

    func setVisible(_ id: String, _ visible: Bool) {
        let was = polling
        if visible { viewers.insert(id) } else { viewers.remove(id) }
        if polling != was { schedule() }
    }

    private func schedule() {
        guard live else { return }
        timer?.invalidate()
        let interval: TimeInterval = polling ? 4 : 30
        timer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.tick() }
        }
        tick()
    }

    func tick() {
        readSample()
        if polling { refresh() }
    }

    func readSample() {
        guard let fh = FileHandle(forReadingAtPath: samplesPath) else { return }
        defer { try? fh.close() }
        let size = (try? fh.seekToEnd()) ?? 0
        try? fh.seek(toOffset: size > 16384 ? size - 16384 : 0)
        let data = (try? fh.readToEnd()) ?? Data()
        let lines = String(decoding: data, as: UTF8.self).split(separator: "\n")
        if let last = lines.last, let s = try? JSONDecoder().decode(WSample.self, from: Data(last.utf8)) {
            sample = s
        }
    }

    func refresh() {
        guard live, !busy else { return }
        busy = true
        let script = self.script
        Task.detached(priority: .utility) {
            let (code, out, err) = Store.run(["/usr/bin/python3", script, "top", "--json"])
            let decoded = try? JSONDecoder().decode(WStatus.self, from: out)
            await MainActor.run {
                self.busy = false
                if let cores = self.sampler.sample() { self.coreLoad = cores }
                if let d = decoded {
                    self.status = d
                    self.updated = Date()
                    self.error = nil
                } else {
                    self.error = "warden failed (\(code)): \(err.prefix(300))"
                }
            }
        }
    }

    /// Runs warden with arguments, then refreshes and shows its last line.
    func warden(_ args: [String]) {
        let script = self.script
        notice = "Working…"
        Task.detached {
            let (code, out, err) = Store.run(["/usr/bin/python3", script] + args)
            let text = String(decoding: out, as: UTF8.self)
                .split(separator: "\n").last.map(String.init) ?? ""
            await MainActor.run {
                self.notice = code == 0 ? text : "warden \(args.first ?? "") failed: \(err.prefix(200))"
                self.refresh()
            }
        }
    }

    /// Pick a folder with the system panel, then start a Remote Control server there.
    func startRCServer() {
        let panel = NSOpenPanel()
        panel.title = "Start a Remote Control server"
        panel.message = "Choose the folder that sessions started from your phone will run in."
        panel.prompt = "Start Server"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = true
        panel.directoryURL = URL(fileURLWithPath: NSHomeDirectory() + "/src")
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        warden(["rc", "start", url.path])
        // The server takes a few seconds to come up; look again shortly.
        DispatchQueue.main.asyncAfter(deadline: .now() + 6) { [weak self] in self?.refresh() }
    }

    func terminate(_ p: WProc) {
        if kill(pid_t(p.pid), SIGTERM) == 0 {
            notice = "Sent SIGTERM to \(p.name) (\(p.pid))."
        } else {
            notice = "Could not signal \(p.pid): \(String(cString: strerror(errno)))"
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in self?.refresh() }
    }

    nonisolated static func run(_ args: [String]) -> (Int32, Data, String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: args[0])
        p.arguments = Array(args.dropFirst())
        var env = ProcessInfo.processInfo.environment
        env["NO_COLOR"] = "1"
        p.environment = env
        let out = Pipe()
        let err = Pipe()
        p.standardOutput = out
        p.standardError = err
        do { try p.run() } catch { return (-1, Data(), "\(error)") }
        var errData = Data()
        let group = DispatchGroup()
        group.enter()
        DispatchQueue.global().async {
            errData = err.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        group.wait()
        p.waitUntilExit()
        return (p.terminationStatus, data, String(decoding: errData, as: UTF8.self))
    }

    // Menu bar label
    var labelIcon: String {
        let level = status?.system.level ?? sample?.level ?? 1
        let free = status?.system.free_pct ?? sample?.free ?? 100
        let runaway = status?.sessions.contains { $0.runaway } ?? false
        if level >= 4 || free < 12 { return "exclamationmark.triangle.fill" }
        if level >= 2 || runaway { return "memorychip.fill" }
        return "memorychip"
    }

    var labelText: String {
        if let s = status { return shortMem(s.sessions.reduce(0) { $0 + $1.mem_mb }) }
        if let s = sample { return shortMem(s.sessions_mb ?? 0) }
        return "warden"
    }
}

// MARK: - Panel open/close tracking

struct WindowObserver: NSViewRepresentable {
    /// false: visible while the window is key (the menu bar panel closes when
    /// it loses focus). true: visible while any part of the window is on screen.
    let occlusion: Bool
    var onWindow: (NSWindow) -> Void = { _ in }
    let onChange: (Bool) -> Void

    func makeNSView(context: Context) -> NSView {
        let v = ObserverView()
        v.occlusion = occlusion
        v.onWindow = onWindow
        v.onChange = onChange
        return v
    }

    func updateNSView(_ nsView: NSView, context: Context) {}

    final class ObserverView: NSView {
        var occlusion = false
        var onWindow: ((NSWindow) -> Void)?
        var onChange: ((Bool) -> Void)?
        private var tokens: [NSObjectProtocol] = []

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            tokens.forEach { NotificationCenter.default.removeObserver($0) }
            tokens = []
            guard let w = window else {
                onChange?(false)
                return
            }
            onWindow?(w)
            let nc = NotificationCenter.default
            if occlusion {
                let report: (Notification) -> Void = { [weak self, weak w] _ in
                    guard let w = w else { return }
                    self?.onChange?(w.occlusionState.contains(.visible) && !w.isMiniaturized)
                }
                for name in [NSWindow.didChangeOcclusionStateNotification, NSWindow.didMiniaturizeNotification,
                             NSWindow.didDeminiaturizeNotification] {
                    tokens.append(nc.addObserver(forName: name, object: w, queue: .main, using: report))
                }
                tokens.append(nc.addObserver(forName: NSWindow.willCloseNotification, object: w, queue: .main) { [weak self] _ in
                    self?.onChange?(false)
                })
                onChange?(true)
            } else {
                tokens.append(nc.addObserver(forName: NSWindow.didBecomeKeyNotification, object: w, queue: .main) { [weak self] _ in
                    self?.onChange?(true)
                })
                tokens.append(nc.addObserver(forName: NSWindow.didResignKeyNotification, object: w, queue: .main) { [weak self] _ in
                    self?.onChange?(false)
                })
                if w.isKeyWindow { onChange?(true) }
            }
        }
    }
}

// MARK: - Views

struct Badge: View {
    let text: String
    let color: Color
    var body: some View {
        Text(text)
            .font(.system(size: 9, weight: .semibold))
            .padding(.horizontal, 5)
            .padding(.vertical, 1)
            .background(color.opacity(0.18), in: Capsule())
            .foregroundStyle(color)
    }
}

struct MemBar: View {
    let fraction: Double
    let color: Color
    var body: some View {
        GeometryReader { g in
            ZStack(alignment: .leading) {
                Capsule().fill(Color.secondary.opacity(0.15))
                Capsule().fill(color).frame(width: max(2, g.size.width * min(1, max(0, fraction))))
            }
        }
        .frame(height: 4)
    }
}

struct SectionHeader: View {
    let title: String
    let detail: String
    var body: some View {
        HStack(alignment: .firstTextBaseline) {
            Text(title).font(.system(size: 11, weight: .bold)).textCase(.uppercase).foregroundStyle(.secondary)
            Text(detail).font(.system(size: 11)).foregroundStyle(.secondary)
            Spacer()
        }
        .padding(.top, 10)
        .padding(.bottom, 2)
    }
}

struct CollapsibleHeader<Trailing: View>: View {
    let title: String
    let detail: String
    @Binding var collapsed: Bool
    @ViewBuilder var trailing: () -> Trailing

    var body: some View {
        HStack(alignment: .center, spacing: 6) {
            Button {
                withAnimation(.easeInOut(duration: 0.15)) { collapsed.toggle() }
            } label: {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Image(systemName: collapsed ? "chevron.right" : "chevron.down")
                        .font(.system(size: 9, weight: .bold)).foregroundStyle(.secondary).frame(width: 10)
                    Text(title).font(.system(size: 11, weight: .bold)).textCase(.uppercase).foregroundStyle(.secondary)
                    Text(detail).font(.system(size: 11)).foregroundStyle(.secondary)
                    Spacer()
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            trailing()
        }
        .padding(.top, 10)
        .padding(.bottom, 2)
    }
}

struct RCRow: View {
    @EnvironmentObject var store: Store
    let r: WRCServer

    var body: some View {
        HStack(spacing: 6) {
            Circle().fill(r.pid != nil ? Color.green : Color.orange).frame(width: 7, height: 7)
                .help(r.pid != nil ? "Running" : "Not running yet: the agent starts it within a minute")
            VStack(alignment: .leading, spacing: 0) {
                HStack(spacing: 4) {
                    Text((r.path as NSString).lastPathComponent).font(.system(size: 12, weight: .semibold)).lineLimit(1)
                    if !r.configured { Badge(text: "not listed", color: .orange) }
                }
                Text("\(home(r.path)) · \(r.name ?? "mac-\(r.tag)")\(r.pid.map { " · pid \($0) · up \(dur(Double(r.age_s)))" } ?? " · starting…")")
                    .font(.system(size: 9)).foregroundStyle(.tertiary).lineLimit(1).truncationMode(.middle)
            }
            Spacer(minLength: 8)
            if r.sessions > 0 {
                Text("\(r.sessions) session\(r.sessions == 1 ? "" : "s")").font(.system(size: 11)).foregroundStyle(.secondary)
            }
            Text(r.pid != nil ? mem(r.mem_mb) : "–").font(.system(size: 11)).monospacedDigit()
                .frame(width: 62, alignment: .trailing)
            Button("Stop") {
                let live = r.sessions > 0 ? "\n\(r.sessions) session(s) it started from your phone will end too." : ""
                store.pending = PendingAction(
                    title: "Stop the Remote Control server for \((r.path as NSString).lastPathComponent)?",
                    message: "Removes \(home(r.path)) from ~/.config/claude-rc/folders, so it stays off after a restart.\(live)",
                    button: "Stop server") { store.warden(["rc", "stop", r.path, "--yes"]) }
            }
            .controlSize(.small)
        }
        .padding(.vertical, 2)
    }
}

/// F: the whole Mac's CPU as one bar split by session, and each core's activity.
struct CPUHeader: View {
    @EnvironmentObject var store: Store
    let st: WStatus
    let colors: [Int: Color]

    var body: some View {
        let n = st.system.ncpu
        let cap = Double(max(n, 1)) * 100
        // The kernel's per-core counters are the live truth; ps's %cpu (the
        // sessions' figures) is a decaying average, so it only fills in until
        // two samples exist.
        let kernel = store.coreLoad.isEmpty ? nil : store.coreLoad.reduce(0, +) * 100
        let total = min(kernel ?? st.system.cpu_sum ?? st.sessions.reduce(0) { $0 + $1.cpu }, cap)
        let sessions = st.sessions.filter { $0.cpu >= 1 }.sorted { $0.cpu > $1.cpu }
        let sessTotal = min(st.sessions.reduce(0) { $0 + $1.cpu }, total)
        let other = max(0, total - sessTotal)
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text("CPU \(macPct(total, n))").font(.system(size: 12, weight: .semibold))
                Text(String(format: "%.1f of %d cores busy", total / 100, n)).font(.system(size: 11)).foregroundStyle(.secondary)
                Spacer()
                HStack(spacing: 10) {
                    legend(.accentColor, "agents \(macPct(sessTotal, n))")
                    legend(otherAppsColor, "other apps \(macPct(other, n))")
                }
            }
            GeometryReader { g in
                HStack(spacing: 0) {
                    ForEach(sessions) { s in
                        Rectangle().fill(colors[s.pid] ?? .accentColor).frame(width: g.size.width * min(s.cpu, cap) / cap)
                            .help("\(s.title): \(macPct(s.cpu, n)) of the Mac, \(coresText(s.cpu))")
                    }
                    Rectangle().fill(otherAppsColor).frame(width: g.size.width * other / cap)
                        .help("Other apps: \(macPct(other, n)) of the Mac, \(coresText(other))")
                    Spacer(minLength: 0)
                }
                .background(Color.secondary.opacity(0.15))
                .clipShape(RoundedRectangle(cornerRadius: 3))
            }
            .frame(height: 8)
            if store.coreLoad.isEmpty {
                Text("Measuring each core…").font(.system(size: 10)).foregroundStyle(.tertiary).frame(height: 20)
            } else {
                HStack(alignment: .bottom, spacing: 2) {
                    ForEach(Array(store.coreLoad.enumerated()), id: \.offset) { i, v in
                        ZStack(alignment: .bottom) {
                            RoundedRectangle(cornerRadius: 1).fill(Color.secondary.opacity(0.12))
                            RoundedRectangle(cornerRadius: 1)
                                .fill(v >= 0.85 ? Color.red : v >= 0.5 ? Color.orange : Color.green)
                                .frame(height: max(1, 20 * v))
                        }
                        .frame(height: 20)
                        .help(String(format: "Core %d: %.0f%% busy", i + 1, v * 100))
                    }
                }
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("Activity of each of the \(store.coreLoad.count) cores")
            }
        }
    }

    func legend(_ c: Color, _ text: String) -> some View {
        HStack(spacing: 4) {
            RoundedRectangle(cornerRadius: 2).fill(c).frame(width: 8, height: 8)
            Text(text).font(.system(size: 10)).foregroundStyle(.secondary)
        }
    }
}

/// Column titles that sort the list below them.
struct SortHeader: View {
    @EnvironmentObject var store: Store
    let nameTitle: String
    var leading: CGFloat = 16

    var body: some View {
        HStack(spacing: 6) {
            if leading > 0 { Color.clear.frame(width: leading - 6, height: 1) }
            column(nameTitle, .name, nil, .leading)
            Spacer(minLength: 8)
            column("CPU", .cpu, 70, .trailing)
            column("Memory", .mem, 72, .trailing)
            Color.clear.frame(width: 22, height: 1)
        }
        .padding(.top, 2)
    }

    func column(_ title: String, _ key: SortKey, _ width: CGFloat?, _ align: Alignment) -> some View {
        Button { store.sort(by: key) } label: {
            HStack(spacing: 2) {
                Text(title)
                if store.sortKey == key {
                    Image(systemName: store.sortAsc ? "chevron.up" : "chevron.down").font(.system(size: 8, weight: .bold))
                }
            }
            .font(.system(size: 10, weight: store.sortKey == key ? .bold : .regular))
            .foregroundStyle(store.sortKey == key ? .primary : .secondary)
            .frame(width: width, alignment: align)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help("Sort by \(title.lowercased())")
    }
}

/// Claude plan usage, as the desktop app shows it: from the status line's rate_limits.
struct UsageSection: View {
    let usage: WUsage?

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if let u = usage {
                ForEach(u.windows) { w in
                    HStack(spacing: 12) {
                        VStack(alignment: .leading, spacing: 1) {
                            Text(w.label).font(.system(size: 12, weight: .semibold))
                            Text(resetText(w)).font(.system(size: 10)).foregroundStyle(.secondary)
                        }
                        .frame(width: 150, alignment: .leading)
                        MemBar(fraction: w.used / 100, color: color(w.used))
                        Text(String(format: "%.0f%% used", w.used)).font(.system(size: 12)).monospacedDigit()
                            .foregroundStyle(w.used >= 90 ? Color.red : .secondary)
                            .frame(width: 72, alignment: .trailing)
                    }
                }
                if u.age_s > 3600 {
                    Text("As of \(dur(Double(u.age_s))) ago: it updates when a Claude Code session's status line refreshes.")
                        .font(.system(size: 10)).foregroundStyle(.tertiary)
                }
            } else {
                Text("Claude usage appears after the next status line update of a Claude Code session in a terminal.")
                    .font(.system(size: 10)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    func color(_ used: Double) -> Color {
        used >= 90 ? .red : used >= 70 ? .orange : .accentColor
    }

    func resetText(_ w: WUsageWindow) -> String {
        if w.expired { return "Reset since last update" }
        guard let t = w.resets_at else { return "" }
        let date = Date(timeIntervalSince1970: t)
        let f = DateFormatter()
        f.dateFormat = Calendar.current.isDate(date, inSameDayAs: Date()) ? "'Resets' h:mm a" : "'Resets' EEEE h:mm a"
        return f.string(from: date)
    }
}

struct SystemHeader: View {
    let s: WSystem
    var body: some View {
        // Memory used as Activity Monitor counts it; the color is macOS's own
        // pressure, since a Mac with most RAM in use can still be fine.
        let usedMB = s.used_mb ?? s.mem_total_mb * (100 - s.free_pct) / 100
        let used = Double(usedMB) / Double(max(s.mem_total_mb, 1))
        let color: Color = s.level >= 4 ? .red : s.level >= 2 ? .orange : .green
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text("RAM \(mem(usedMB)) of \(mem(s.mem_total_mb)) used").font(.system(size: 12, weight: .semibold))
                Badge(text: "pressure \(levelName(s.level))", color: color)
                Spacer()
            }
            MemBar(fraction: used, color: color)
            HStack(spacing: 14) {
                if let cached = s.cached_mb { Text("cached files \(mem(cached))") }
                Text("swap \(mem(s.swap_mb))")
                Text("compressed \(mem(s.compressed_mb))")
            }
            .font(.system(size: 11))
            .foregroundStyle(.secondary)
        }
    }
}

struct ProcRow: View {
    @EnvironmentObject var store: Store
    let p: WProc
    let totalMB: Int
    let ncpu: Int

    var icon: String {
        switch p.kind {
        case "claude": return "sparkle"
        case "server": return "server.rack"
        case "detached": return "arrow.up.forward.square"
        default: return "terminal"
        }
    }

    var body: some View {
        HStack(spacing: 6) {
            Image(systemName: icon).frame(width: 14).foregroundStyle(.secondary)
            VStack(alignment: .leading, spacing: 0) {
                Text(p.desc).font(.system(size: 11, design: .monospaced)).lineLimit(1).truncationMode(.middle)
                Text("pid \(p.pid) · \(p.kind ?? "process") · up \(dur(Double(p.age_s)))\(p.nice > 0 ? " · nice \(p.nice)" : "")")
                    .font(.system(size: 9)).foregroundStyle(.tertiary)
            }
            Spacer(minLength: 8)
            Text(macPct(p.cpu, ncpu)).font(.system(size: 11)).monospacedDigit()
                .foregroundStyle(p.cpu > 100 ? .orange : .secondary).frame(width: 54, alignment: .trailing)
                .help("\(macPct(p.cpu, ncpu)) of the Mac, \(coresText(p.cpu))")
            Text(mem(p.mem_mb)).font(.system(size: 11)).monospacedDigit()
                .foregroundStyle(p.mem_mb > 4096 ? .red : .primary).frame(width: 62, alignment: .trailing)
            if p.kind != "claude" {
                Button {
                    store.pending = PendingAction(
                        title: "Stop \(p.name) (pid \(p.pid))?",
                        message: "Sends SIGTERM to:\n\(p.desc)\nIts children may keep running; use Stop tasks for the whole session.",
                        button: "Stop process") { store.terminate(p) }
                } label: { Image(systemName: "xmark.circle") }
                .buttonStyle(.borderless)
                .help("Stop this process (SIGTERM)")
            } else {
                Color.clear.frame(width: 16)
            }
        }
        .padding(.vertical, 1)
    }
}

struct SessionRow: View {
    @EnvironmentObject var store: Store
    let s: WSession
    let maxMB: Int
    let ncpu: Int
    let color: Color

    var isOpen: Bool { store.expanded.contains(s.pid) }

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 6) {
                Image(systemName: isOpen ? "chevron.down" : "chevron.right")
                    .font(.system(size: 9, weight: .bold)).foregroundStyle(.secondary).frame(width: 10)
                RoundedRectangle(cornerRadius: 2).fill(s.cpu >= 1 ? color : Color.secondary.opacity(0.3))
                    .frame(width: 8, height: 8)
                    .help(s.cpu >= 1 ? "Its color in the CPU bar" : "Not using the CPU")
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 4) {
                        Text(s.title).font(.system(size: 12, weight: .semibold)).lineLimit(1)
                        if s.runaway { Badge(text: "runaway", color: .red) }
                        if s.archived { Badge(text: "archived", color: .purple) }
                        else if s.idle { Badge(text: "idle", color: .orange) }
                    }
                    Text("\((s.cwd as NSString?)?.lastPathComponent ?? "?") · pid \(s.pid) · idle \(dur(s.idle_s)) · \(s.procs.count) procs")
                        .font(.system(size: 10)).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer(minLength: 8)
                VStack(alignment: .trailing, spacing: 0) {
                    Text(macPct(s.cpu, ncpu)).font(.system(size: 12, weight: .semibold)).monospacedDigit()
                        .foregroundStyle(s.cpu > 200 ? .orange : .primary)
                    Text(coresText(s.cpu)).font(.system(size: 10)).monospacedDigit().foregroundStyle(.secondary)
                }
                .frame(width: 70, alignment: .trailing)
                .help("\(macPct(s.cpu, ncpu)) of the whole Mac (\(ncpu) cores), or \(coresText(s.cpu))")
                Text(mem(s.mem_mb)).font(.system(size: 12, weight: .semibold)).monospacedDigit()
                    .foregroundStyle(s.runaway ? .red : .primary).frame(width: 72, alignment: .trailing)
                Menu {
                    Button("Stop tasks… (keeps the session)") {
                        store.pending = PendingAction(
                            title: "Stop the tasks of “\(s.title)”?",
                            message: "Stops its Bash tasks, dev servers and detached processes. Claude and its MCP servers keep running.",
                            button: "Stop tasks") { store.warden(["kill-session", String(s.pid), "--yes"]) }
                    }
                    Button("Stop the whole session…") {
                        store.pending = PendingAction(
                            title: "Stop the whole session “\(s.title)”?",
                            message: "Stops Claude itself and every process it started.",
                            button: "Stop session") { store.warden(["kill-session", String(s.pid), "--with-claude", "--yes"]) }
                    }
                    Divider()
                    Button("Copy working directory") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(s.cwd ?? "", forType: .string)
                    }
                } label: { Image(systemName: "ellipsis.circle") }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .frame(width: 22)
            }
            .contentShape(Rectangle())
            .onTapGesture {
                if isOpen { store.expanded.remove(s.pid) } else { store.expanded.insert(s.pid) }
            }
            MemBar(fraction: Double(s.mem_mb) / Double(max(1, maxMB)), color: s.runaway ? .red : .accentColor)
                .padding(.leading, 30)
            if isOpen {
                VStack(alignment: .leading, spacing: 0) {
                    let procs = store.ordered(s.procs, name: { $0.desc }, cpu: { $0.cpu }, mem: { $0.mem_mb })
                    ForEach(procs.prefix(40)) { p in ProcRow(p: p, totalMB: s.mem_mb, ncpu: ncpu) }
                    if s.procs.count > 40 {
                        Text("… \(s.procs.count - 40) more").font(.system(size: 10)).foregroundStyle(.secondary)
                    }
                }
                .padding(.leading, 30)
                .padding(.top, 2)
            }
        }
        .padding(.vertical, 4)
    }
}

struct LeftoverRow: View {
    @EnvironmentObject var store: Store
    let l: WLeftover

    var body: some View {
        HStack(spacing: 6) {
            Badge(text: l.tier, color: ["dead", "gone", "archived"].contains(l.tier) ? .red : .orange)
                .frame(width: 58, alignment: .leading)
            VStack(alignment: .leading, spacing: 0) {
                Text(l.procs.first?.desc ?? l.command).font(.system(size: 11, design: .monospaced)).lineLimit(1).truncationMode(.middle)
                Text("\(l.owner_title ?? (l.owner_pid.map { "pid \($0) (exited)" } ?? "no session")) · \(home(l.cwd))")
                    .font(.system(size: 9)).foregroundStyle(.tertiary).lineLimit(1).truncationMode(.middle)
            }
            Spacer(minLength: 8)
            Text("\(l.procs.count)p").font(.system(size: 11)).foregroundStyle(.secondary)
            Text(mem(l.mem_mb)).font(.system(size: 11)).monospacedDigit().frame(width: 62, alignment: .trailing)
            Button("Reap") {
                store.pending = PendingAction(
                    title: "Stop this leftover group (\(l.procs.count) processes)?",
                    message: "\(l.reason).\n\(l.command.prefix(200))",
                    button: "Reap") { store.warden(["reap", "--tier", l.tier, "--root", String(l.root_pid), "--yes"]) }
            }
            .controlSize(.small)
        }
        .padding(.vertical, 2)
    }
}

struct ContentHeightKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = max(value, nextValue()) }
}

enum PanelMode { case menu, window, render }

/// PanelView's own state: the window it is in, and the list's natural height.
/// A ScrollView in a menu bar window has no ideal height of its own and
/// collapses to zero, so it gets this one.
final class PanelLocal: ObservableObject {
    weak var hostWindow: NSWindow?
    @Published var listHeight: CGFloat = 0
}

struct PanelView: View {
    @EnvironmentObject var store: Store
    var mode: PanelMode = .menu
    var rendering: Bool { mode == .render }
    @AppStorage("windowOnTop") private var onTop = false
    @AppStorage("collapsed.rc") private var rcCollapsed = false
    @AppStorage("collapsed.leftovers") private var leftoversCollapsed = false
    @AppStorage("collapsed.others") private var othersCollapsed = false
    // Not @State: in newer SDKs @State is a macro whose plugin ships only with
    // Xcode, and the app must build with the Command Line Tools alone.
    @StateObject private var local = PanelLocal()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("Warden").font(.system(size: 14, weight: .bold))
                if store.busy { ProgressView().controlSize(.small).scaleEffect(0.7) }
                Spacer()
                if let u = store.updated {
                    Text(u, style: .time).font(.system(size: 10)).foregroundStyle(.secondary)
                }
                if mode == .window {
                    Button { onTop.toggle(); applyLevel() } label: {
                        Image(systemName: onTop ? "pin.fill" : "pin")
                    }
                    .buttonStyle(.borderless).help(onTop ? "Stop keeping the window on top" : "Keep the window on top")
                } else {
                    Button { store.openMain?() } label: { Image(systemName: "macwindow") }
                        .buttonStyle(.borderless).help("Open in a window")
                }
                Button { store.refresh() } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless).help("Refresh now")
            }
            .padding(.bottom, 8)

            if let st = store.status {
                SystemHeader(s: st.system)
                CPUHeader(st: st, colors: sessionColors(st)).padding(.top, 8)
                Divider().padding(.top, 8)
                UsageSection(usage: st.usage).padding(.top, 8)
                Divider().padding(.top, 8)
                ScrollView {
                    VStack(alignment: .leading, spacing: 0) {
                        content(st)
                    }
                    .padding(.trailing, 4)
                    .background(GeometryReader { g in
                        Color.clear.preference(key: ContentHeightKey.self, value: g.size.height)
                    })
                }
                .frame(height: mode == .window ? nil : min(max(local.listHeight, 60), 620))
                .frame(maxHeight: mode == .window ? .infinity : nil)
                .onPreferenceChange(ContentHeightKey.self) { local.listHeight = $0 }
            } else if let e = store.error {
                Text(e).font(.system(size: 11)).foregroundStyle(.red)
            } else {
                HStack { ProgressView().controlSize(.small); Text("Reading processes…").foregroundStyle(.secondary) }
                    .frame(maxWidth: .infinity, minHeight: 80)
            }

            Divider().padding(.vertical, 6)
            HStack {
                if let n = store.notice {
                    Text(n).font(.system(size: 10)).foregroundStyle(.secondary).lineLimit(2)
                } else if let e = store.error, store.status != nil {
                    Text(e).font(.system(size: 10)).foregroundStyle(.red).lineLimit(2)
                }
                Spacer()
                Button("Quit Warden") { NSApp.terminate(nil) }.controlSize(.small)
            }
        }
        .padding(12)
        .frame(width: mode == .window ? nil : 600)
        .frame(minWidth: mode == .window ? 520 : nil, maxWidth: mode == .window ? .infinity : nil,
               minHeight: mode == .window ? 360 : nil, maxHeight: mode == .window ? .infinity : nil,
               alignment: .top)
        .background(Group {
            if mode == .menu {
                WindowObserver(occlusion: false) { w in local.hostWindow = w } onChange: { store.setVisible("menu", $0) }
            } else if mode == .window {
                WindowObserver(occlusion: true) { w in
                    local.hostWindow = w
                    applyLevel()
                } onChange: { store.setVisible("window", $0) }
            }
        })
        .onAppear {
            if mode == .menu { store.setVisible("menu", true) }
            if mode == .window { NSApp.setActivationPolicy(.regular) }
        }
        .onDisappear {
            if mode == .window {
                store.setVisible("window", false)
                NSApp.setActivationPolicy(.accessory)
            }
        }
        .alert(store.pending?.title ?? "", isPresented: Binding(
            get: { store.pending != nil },
            set: { if !$0 { store.pending = nil } }
        )) {
            Button(store.pending?.button ?? "OK", role: .destructive) {
                store.pending?.run()
                store.pending = nil
            }
            Button("Cancel", role: .cancel) { store.pending = nil }
        } message: {
            Text(store.pending?.message ?? "")
        }
    }

    func applyLevel() {
        local.hostWindow?.level = onTop ? .floating : .normal
    }

    @ViewBuilder
    func content(_ st: WStatus) -> some View {
        let total = st.sessions.reduce(0) { $0 + $1.mem_mb }
        let cpu = st.sessions.reduce(0.0) { $0 + $1.cpu }
        let n = st.system.ncpu
        SectionHeader(title: "Agent sessions",
                      detail: "\(st.sessions.count) · \(mem(total)) · CPU \(macPct(cpu, n)) of Mac, \(coresText(cpu))")
        SortHeader(nameTitle: "Session", leading: 30)
        let maxMB = max(st.sessions.map { $0.mem_mb }.max() ?? 1, 1024)
        let colors = sessionColors(st)
        ForEach(store.ordered(st.sessions, name: { $0.title }, cpu: { $0.cpu }, mem: { $0.mem_mb })) { s in
            SessionRow(s: s, maxMB: maxMB, ncpu: n, color: colors[s.pid] ?? .accentColor)
            Divider().opacity(0.4)
        }
        let rcs = st.rc_list ?? []
        CollapsibleHeader(title: "Remote Control servers",
                          detail: "\(rcs.filter { $0.pid != nil }.count) running · \(mem(st.rc_servers.mem_mb))",
                          collapsed: $rcCollapsed) {
            Button { store.startRCServer() } label: { Label("Start New", systemImage: "plus") }
                .controlSize(.small)
                .help("Choose a folder and start a Remote Control server there")
        }
        if !rcCollapsed {
            if rcs.isEmpty {
                Text("None. Start one to open sessions in a folder from your phone.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }
            ForEach(rcs) { r in RCRow(r: r) }
        }

        let auto = st.leftovers.filter { ["dead", "gone", "archived"].contains($0.tier) }
        CollapsibleHeader(title: "Leftovers",
                          detail: "\(st.leftovers.count) groups · \(mem(st.leftovers.reduce(0) { $0 + $1.mem_mb }))",
                          collapsed: $leftoversCollapsed) {
            if !auto.isEmpty {
                Button("Reap dead/gone/archived") {
                    store.pending = PendingAction(
                        title: "Stop \(auto.count) leftover groups?",
                        message: "The agent would stop these within a minute anyway.",
                        button: "Reap") { store.warden(["reap", "--yes"]) }
                }
                .controlSize(.small)
            }
        }
        if !leftoversCollapsed {
            if st.leftovers.isEmpty {
                Text("None. The agent stops dead, gone and archived leftovers every 30 s.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }
            ForEach(st.leftovers) { l in LeftoverRow(l: l) }
        }

        CollapsibleHeader(title: "Other apps",
                          detail: "\(mem(st.others.reduce(0) { $0 + $1.mem_mb })) · not started by an agent",
                          collapsed: $othersCollapsed) { EmptyView() }
        if !othersCollapsed {
            SortHeader(nameTitle: "App", leading: 0)
            otherApps(st)
        }
    }

    /// A color per session that stays put while the list is re-sorted.
    func sessionColors(_ st: WStatus) -> [Int: Color] {
        var out: [Int: Color] = [:]
        for (i, pid) in st.sessions.map({ $0.pid }).sorted().enumerated() {
            out[pid] = sessionPalette[i % sessionPalette.count]
        }
        return out
    }

    @ViewBuilder
    func otherApps(_ st: WStatus) -> some View {
        ForEach(store.ordered(st.others, name: { $0.name }, cpu: { $0.cpu }, mem: { $0.mem_mb })) { o in
            HStack(spacing: 6) {
                Text(o.name).font(.system(size: 11)).lineLimit(1)
                Text("\(o.procs)p").font(.system(size: 10)).foregroundStyle(.tertiary)
                Spacer(minLength: 8)
                Text(macPct(o.cpu, st.system.ncpu)).font(.system(size: 11)).monospacedDigit()
                    .foregroundStyle(.secondary).frame(width: 70, alignment: .trailing)
                    .help("\(macPct(o.cpu, st.system.ncpu)) of the Mac, \(coresText(o.cpu))")
                Text(mem(o.mem_mb)).font(.system(size: 11)).monospacedDigit().frame(width: 72, alignment: .trailing)
                Color.clear.frame(width: 22)
            }
            .padding(.vertical, 1)
        }
    }
}

struct MenuLabel: View {
    @ObservedObject var store: Store
    @Environment(\.openWindow) private var openWindow
    var body: some View {
        HStack(spacing: 3) {
            Image(systemName: store.labelIcon)
            Text(store.labelText).monospacedDigit()
        }
        .onAppear { store.openMain = { openMainWindow() } }
    }

    func openMainWindow() {
        openWindow(id: "main")
        NSApp.activate(ignoringOtherApps: true)
    }
}

/// `Warden --render out.png [status.json]` draws the panel to a PNG and exits,
/// so the layout can be checked without opening the menu bar.
@MainActor
func renderPanel(to path: String, json: String?, window: Bool = false) -> Int32 {
    let store = Store(polling: false)
    let data: Data
    if let json = json, let d = FileManager.default.contents(atPath: json) {
        data = d
    } else {
        data = Store.run(["/usr/bin/python3", store.script, "top", "--json"]).1
    }
    do {
        store.status = try JSONDecoder().decode(WStatus.self, from: data)
    } catch {
        FileHandle.standardError.write("cannot decode status: \(error)\n".data(using: .utf8)!)
        return 1
    }
    store.updated = Date()
    if let fixed = store.status?.cores {
        store.coreLoad = fixed
    } else {
        _ = store.sampler.sample()
        usleep(500_000)
        store.coreLoad = store.sampler.sample() ?? []
    }
    // Draw through a real AppKit window, as the menu bar panel does, so
    // scroll views, buttons and menus look the way they do in the app.
    _ = NSApplication.shared
    let host = NSHostingView(rootView: PanelView(mode: window ? .window : .render).environmentObject(store)
        .background(Color(nsColor: .windowBackgroundColor)))
    host.layoutSubtreeIfNeeded()
    let size = window ? NSSize(width: 560, height: 760) : host.fittingSize
    host.frame = NSRect(origin: .zero, size: size)
    let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
    window.contentView = host
    window.appearance = NSAppearance(named: .darkAqua)
    window.backgroundColor = .windowBackgroundColor
    host.layoutSubtreeIfNeeded()
    RunLoop.main.run(until: Date().addingTimeInterval(0.3))
    guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return 1 }
    host.cacheDisplay(in: host.bounds, to: rep)
    guard let png = rep.representation(using: .png, properties: [:]) else { return 1 }
    FileManager.default.createFile(atPath: path, contents: png)
    print("wrote \(path) \(Int(size.width))x\(Int(size.height)) pt")
    return 0
}

@main
enum Main {
    static func main() {
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--render"), i + 1 < args.count {
            let code = MainActor.assumeIsolated {
                renderPanel(to: args[i + 1], json: i + 2 < args.count && !args[i + 2].hasPrefix("--") ? args[i + 2] : nil,
                            window: args.contains("--window"))
            }
            exit(code)
        }
        WardenBarApp.main()
    }
}

/// Opening the app again (Finder, Spotlight, `open -a Warden`) while it runs
/// brings back the window.
final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        Self.setUp()
    }

    /// Installed from the dmg: on first launch from Applications, set up the
    /// command line tool, background agents and status line hook with the
    /// bundled warden.py, and open at login. A checkout install
    /// (scripts/build-app.sh --install) has done both already.
    static func setUp() {
        let bundle = Bundle.main.bundlePath
        guard bundle.hasSuffix(".app"), !bundle.hasPrefix("/Volumes/"),
              !bundle.contains("/AppTranslocation/") else { return }
        let home = NSHomeDirectory()
        let fm = FileManager.default
        let link = home + "/.local/bin/warden"
        if (try? fm.destinationOfSymbolicLink(atPath: link)) == nil,
           let script = Bundle.main.path(forResource: "warden", ofType: "py") {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            p.arguments = [script, "install"]
            // What install did (and which settings file it changed) goes to a log.
            let logs = home + "/Library/Logs/warden"
            try? fm.createDirectory(atPath: logs, withIntermediateDirectories: true)
            let log = logs + "/setup.log"
            fm.createFile(atPath: log, contents: nil)
            let out = FileHandle(forWritingAtPath: log) ?? FileHandle.nullDevice
            p.standardOutput = out
            p.standardError = out
            try? p.run()
        }
        let checkoutAgent = home + "/Library/LaunchAgents/io.github.htxryan.warden.app.plist"
        if !fm.fileExists(atPath: checkoutAgent), SMAppService.mainApp.status != .enabled {
            try? SMAppService.mainApp.register()
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        MainActor.assumeIsolated { Store.shared.openMain?() }
        return true
    }
}

struct WardenBarApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var store = Store.shared

    var body: some Scene {
        Window("Warden", id: "main") {
            PanelView(mode: .window).environmentObject(store)
        }
        .defaultSize(width: 600, height: 900)
        .defaultPosition(.trailing)

        MenuBarExtra {
            PanelView().environmentObject(store)
        } label: {
            MenuLabel(store: store)
        }
        .menuBarExtraStyle(.window)
    }
}
