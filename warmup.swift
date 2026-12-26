import AppKit
import Foundation
import Vision

let pmd: String = {
    let fm = FileManager.default
    let env = ProcessInfo.processInfo.environment
    if let given = env["PMD"], !given.isEmpty { return given }
    let usual = "/Library/Frameworks/Python.framework/Versions/3.12/bin/pymobiledevice3"
    let dirs = (env["PATH"] ?? "").split(separator: ":").map(String.init) + ["/opt/homebrew/bin", "/usr/local/bin"]
    let all = [usual] + dirs.map { $0 + "/pymobiledevice3" }
    return all.first { fm.isExecutableFile(atPath: $0) } ?? usual
}()
let shotPath = "/tmp/warmup-frame.png"
let framesDir = "/tmp/warmup-frames"
let errPath = "/tmp/warmup-pmd.err"
let tunnelPath = "/tmp/warmup-tunnel.out"
let trafficPath = "/tmp/warmup-traffic.txt"
let trafficErrPath = "/tmp/warmup-traffic.err"
var frameNo = 0

// Plain pids, because the signal handler may touch nothing heavier.
var tunnelPid: Int32 = 0
var childPid: Int32 = 0
var trafficPid: Int32 = 0

func resetFrames() {
    let fm = FileManager.default
    try? fm.removeItem(atPath: framesDir)
    try? fm.createDirectory(atPath: framesDir, withIntermediateDirectories: true)
}

func keepFrame(_ label: String) {
    frameNo += 1
    let name = String(format: "%03d.jpg", frameNo)
    let dest = framesDir + "/" + name
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/sips")
    p.arguments = ["-Z", "540", "-s", "format", "jpeg", "-s", "formatOptions", "60", shotPath, "--out", dest]
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    do { try p.run() } catch { return }
    guard waitFor(p, seconds: 10) else {
        kill(p.processIdentifier, SIGKILL)
        return
    }
    guard p.terminationStatus == 0 else { return }
    let index = framesDir + "/index.tsv"
    if !FileManager.default.fileExists(atPath: index) {
        FileManager.default.createFile(atPath: index, contents: nil)
    }
    if let handle = FileHandle(forWritingAtPath: index) {
        handle.seekToEndOfFile()
        handle.write(Data("\(name)\t\(label)\n".utf8))
        try? handle.close()
    }
}

func stopOnSignals() {
    let handler: @convention(c) (Int32) -> Void = { sig in
        if childPid > 0 { kill(childPid, SIGTERM) }
        if trafficPid > 0 { kill(trafficPid, SIGTERM) }
        if tunnelPid > 0 {
            // Ctrl+C lets the tunnel close itself, SIGTERM is for when it does not.
            kill(tunnelPid, SIGINT)
            usleep(700_000)
            kill(tunnelPid, SIGTERM)
        }
        _exit(128 + sig)
    }
    signal(SIGTERM, handler)
    signal(SIGINT, handler)
    signal(SIGPIPE, SIG_IGN)
}

func emptyFile(_ path: String) -> FileHandle? {
    // Traffic and errors are nobody else's business on a shared Mac.
    try? FileManager.default.removeItem(atPath: path)
    _ = FileManager.default.createFile(atPath: path, contents: nil, attributes: [.posixPermissions: 0o600])
    return FileHandle(forWritingAtPath: path)
}

func fileSize(_ path: String) -> Int {
    ((try? FileManager.default.attributesOfItem(atPath: path)[.size] as? NSNumber) ?? nil)?.intValue ?? 0
}

func waitFor(_ p: Process, seconds: Double) -> Bool {
    let end = Date().addingTimeInterval(seconds)
    while p.isRunning {
        if Date() > end { return false }
        usleep(20_000)
    }
    return true
}

/// Why the run ends early. Each kind has its own exit code, the page names it.
enum Halt: Error {
    case phone(String)
    case limited(String)
    case person(String)
    case proxy(String)

    var code: Int32 {
        switch self {
        case .phone: return 1
        case .limited: return 3
        case .person: return 4
        case .proxy: return 6
        }
    }

    var reason: String {
        switch self {
        case .phone(let text), .limited(let text), .person(let text), .proxy(let text): return text
        }
    }
}

struct KnownError: Decodable {
    let match: [String]
    let text: String
    let retry: Bool
}

/// The same list the page uses. Without the file the raw text is shown.
let knownErrors: [KnownError] = {
    let home = URL(fileURLWithPath: CommandLine.arguments[0]).deletingLastPathComponent()
    guard let data = try? Data(contentsOf: home.appendingPathComponent("web/errors.json")) else { return [] }
    return (try? JSONDecoder().decode([KnownError].self, from: data)) ?? []
}()

func explain(_ raw: String, fallback: String) -> (text: String, retry: Bool) {
    let low = raw.lowercased()
    if let known = knownErrors.first(where: { $0.match.contains { low.contains($0.lowercased()) } }) {
        return (known.text, known.retry)
    }
    // The error box ends with a border and long advice ends with a link, skip both.
    let line = raw.split(separator: "\n").last { $0.contains { $0.isLetter } && !$0.contains("://") }
    return (line.map { $0.trimmingCharacters(in: CharacterSet(charactersIn: " │|\r\t")) } ?? fallback, true)
}

final class Phone {
    let udid: String?
    let ownTunnel: Bool
    var host = ""
    var port = ""
    var tunnel: Process?
    var reconnects = 0

    init(udid: String?, rsd: (String, String)?) {
        self.udid = udid
        ownTunnel = rsd == nil
        if let rsd {
            host = rsd.0
            port = rsd.1
        }
    }

    private struct Failure: Error {
        let text: String
        let retry: Bool
    }

    private func start(_ p: Process) throws {
        do { try p.run() } catch {
            throw Failure(text: "не запустился \(pmd). Поставь pymobiledevice3 или укажи путь в PMD", retry: false)
        }
    }

    private func reasonFromFile(_ fallback: String, _ path: String = errPath) -> Failure {
        let raw = (try? String(contentsOfFile: path, encoding: .utf8)) ?? ""
        let why = explain(raw, fallback: fallback)
        return Failure(text: why.text, retry: why.retry)
    }

    private func openTunnel() throws {
        guard ownTunnel else { return }
        closeTunnel()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: pmd)
        p.arguments = ["remote", "start-tunnel", "--native", "--script-mode", "-t", "usb"]
            + (udid.map { ["--udid", $0] } ?? [])
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = emptyFile(tunnelPath)
        p.standardError = emptyFile(errPath)
        try start(p)
        tunnel = p
        tunnelPid = p.processIdentifier
        let end = Date().addingTimeInterval(45)
        while Date() < end {
            let text = (try? String(contentsOfFile: tunnelPath, encoding: .utf8)) ?? ""
            if text.contains("\n") {
                let parts = text.split(whereSeparator: { $0 == " " || $0 == "\n" }).map(String.init)
                if parts.count >= 2 {
                    host = parts[0]
                    port = parts[1]
                    return
                }
            }
            if !p.isRunning { break }
            usleep(50_000)
        }
        closeTunnel()
        throw reasonFromFile("телефон по кабелю не ответил")
    }

    func closeTunnel() {
        guard let p = tunnel else { return }
        if p.isRunning { p.interrupt() }
        if !waitFor(p, seconds: 2) {
            p.terminate()
            if !waitFor(p, seconds: 2) { kill(p.processIdentifier, SIGKILL) }
        }
        tunnel = nil
        tunnelPid = 0
    }

    private func once(_ args: [String], stdin: String?, timeout: Double) throws {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: pmd)
        p.arguments = args + ["--rsd", host, port]
        p.standardOutput = FileHandle.nullDevice
        p.standardError = emptyFile(errPath)
        let input = Pipe()
        if stdin == nil {
            p.standardInput = FileHandle.nullDevice
        } else {
            p.standardInput = input
        }
        try start(p)
        childPid = p.processIdentifier
        defer { childPid = 0 }
        if let stdin {
            try? input.fileHandleForWriting.write(contentsOf: Data(stdin.utf8))
            try? input.fileHandleForWriting.close()
        }
        guard waitFor(p, seconds: timeout) else {
            p.terminate()
            if !waitFor(p, seconds: 2) { kill(p.processIdentifier, SIGKILL) }
            throw Failure(text: "телефон не ответил за \(Int(timeout)) с", retry: true)
        }
        guard p.terminationStatus == 0 else {
            throw reasonFromFile("команда закончилась с кодом \(p.terminationStatus)")
        }
    }

    /// Three tries with growing pauses, each on a fresh tunnel: the Mac itself can take
    /// the tunnel away mid-run. Errors only a person can fix are not repeated.
    private func attempt(_ work: () throws -> Void) throws {
        var pauses: [UInt32] = [1, 3]
        while true {
            do {
                if ownTunnel && tunnel?.isRunning != true { try openTunnel() }
                try work()
                return
            } catch let failure as Failure {
                guard failure.retry, !pauses.isEmpty else { throw Halt.phone(failure.text) }
                reconnects += 1
                guard reconnects <= 8 else { throw Halt.phone("\(failure.text). Связь рвётся слишком часто, проверь кабель") }
                let pause = pauses.removeFirst()
                log("\(failure.text). Повторю через \(pause) с")
                closeTunnel()
                sleep(pause)
            }
        }
    }

    func connect() throws {
        try attempt {}
    }

    func shoot() throws {
        try attempt {
            // An old picture must not pass for a new one.
            try? FileManager.default.removeItem(atPath: shotPath)
            try once(["developer", "dvt", "screenshot", shotPath], stdin: nil, timeout: 60)
            guard fileSize(shotPath) > 10_000 else { throw Failure(text: "снимок экрана пустой", retry: true) }
        }
    }

    func gestures(_ script: String) throws {
        try attempt {
            try once(["developer", "core-device", "universal-hid-service", "session"], stdin: script, timeout: 60)
        }
    }

    /// Packets the phone sent and received while the work was going on.
    func traffic(during work: () throws -> Void) throws -> [Packet] {
        var pauses: [UInt32] = [1, 3]
        while true {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: pmd)
            // Not over the tunnel: this service answers on the cable only.
            p.arguments = ["pcap", "--count", "6000"] + (udid.map { ["--udid", $0] } ?? [])
            p.environment = ProcessInfo.processInfo.environment.merging(["PYTHONUNBUFFERED": "1"]) { _, new in new }
            p.standardInput = FileHandle.nullDevice
            p.standardOutput = emptyFile(trafficPath)
            p.standardError = emptyFile(trafficErrPath)
            defer { try? FileManager.default.removeItem(atPath: trafficPath) }
            do {
                try start(p)
                trafficPid = p.processIdentifier
                defer {
                    if p.isRunning { p.terminate() }
                    if !waitFor(p, seconds: 2) { kill(p.processIdentifier, SIGKILL) }
                    trafficPid = 0
                }
                // The first packet of anything on the phone means the recording is on.
                let end = Date().addingTimeInterval(8)
                while Date() < end && p.isRunning && fileSize(trafficPath) == 0 { usleep(50_000) }
                if !p.isRunning && p.terminationStatus != 0 {
                    throw reasonFromFile("запись сети не включилась", trafficErrPath)
                }
                try work()
                _ = waitFor(p, seconds: 2)
                return readPackets(trafficPath)
            } catch let failure as Failure {
                guard failure.retry, !pauses.isEmpty else {
                    throw Halt.proxy("Прокси не проверить: \(failure.text)")
                }
                let pause = pauses.removeFirst()
                log("\(failure.text). Повторю через \(pause) с")
                sleep(pause)
            }
        }
    }

    func closeInstagram() -> Bool {
        (try? attempt { try once(["developer", "dvt", "pkill", "Instagram"], stdin: nil, timeout: 30) }) != nil
    }

    func openInstagram(fresh: Bool = false) throws {
        let args = ["developer", "dvt", "launch"] + (fresh ? [] : ["--no-kill-existing"]) + ["com.burbn.instagram"]
        do {
            try attempt { try once(args, stdin: nil, timeout: 60) }
        } catch let halt as Halt {
            // Without Instagram on the screen the taps would land in some other app.
            throw Halt.phone("Instagram не открылся: \(halt.reason)")
        }
    }
}

func loadCG(_ path: String) -> CGImage? {
    guard let img = NSImage(contentsOfFile: path) else { return nil }
    var rect = NSRect(origin: .zero, size: img.size)
    return img.cgImage(forProposedRect: &rect, context: nil, hints: nil)
}

struct Pixels {
    let data: [UInt8]
    let w: Int
    let h: Int

    init?(_ cg: CGImage) {
        let w = cg.width
        let h = cg.height
        var data = [UInt8](repeating: 0, count: w * h * 4)
        let ok = data.withUnsafeMutableBytes { raw -> Bool in
            guard let ctx = CGContext(
                data: raw.baseAddress,
                width: w,
                height: h,
                bitsPerComponent: 8,
                bytesPerRow: w * 4,
                space: CGColorSpaceCreateDeviceRGB(),
                bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ) else { return false }
            ctx.draw(cg, in: CGRect(x: 0, y: 0, width: w, height: h))
            return true
        }
        guard ok else { return nil }
        self.data = data
        self.w = w
        self.h = h
    }

    func red(_ x: Int, _ y: Int) -> Bool {
        let i = (y * w + x) * 4
        let r = Int(data[i])
        let g = Int(data[i + 1])
        let b = Int(data[i + 2])
        return r > 190 && g < 90 && b < 110 && r > g + 80
    }

    /// Nearly the same colour as the point the spot started from.
    func alike(_ x: Int, _ y: Int, _ from: Int) -> Bool {
        let i = (y * w + x) * 4
        return (0..<3).allSatisfy { abs(Int(data[i + $0]) - Int(data[from + $0])) <= 16 }
    }

    /// A red spot of the size and fill of a heart icon, anywhere in the column.
    /// Its height on the screen differs from post to post, and a red thing in the
    /// video is larger, smaller or of another shape. The icon has one flat colour,
    /// which keeps it apart from a red thing right behind it.
    func redHeart(x: ClosedRange<Double>, y: ClosedRange<Double>) -> Bool {
        let step = 2
        let left = Int(x.lowerBound * Double(w))
        let top = Int(y.lowerBound * Double(h))
        let cols = (Int(x.upperBound * Double(w)) - left) / step
        let rows = (Int(y.upperBound * Double(h)) - top) / step
        guard cols > 0, rows > 0 else { return false }
        var seen = [Bool](repeating: false, count: cols * rows)
        for start in 0..<(cols * rows) where !seen[start] {
            seen[start] = true
            guard red(left + start % cols * step, top + start / cols * step) else { continue }
            let from = ((top + start / cols * step) * w + left + start % cols * step) * 4
            var stack = [start]
            var count = 0
            var minX = cols, maxX = 0, minY = rows, maxY = 0
            while let at = stack.popLast() {
                let cx = at % cols
                let cy = at / cols
                count += 1
                minX = min(minX, cx); maxX = max(maxX, cx)
                minY = min(minY, cy); maxY = max(maxY, cy)
                for (nx, ny) in [(cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)]
                where nx >= 0 && nx < cols && ny >= 0 && ny < rows && !seen[ny * cols + nx]
                    && alike(left + nx * step, top + ny * step, from) {
                    seen[ny * cols + nx] = true
                    stack.append(ny * cols + nx)
                }
            }
            let bw = Double(maxX - minX + 1)
            let bh = Double(maxY - minY + 1)
            let width = bw * Double(step) / Double(w)
            let fill = Double(count) / (bw * bh)
            if width > 0.035 && width < 0.1 && bw / bh > 0.85 && bw / bh < 1.5 && fill > 0.45 && fill < 0.88 {
                return true
            }
        }
        return false
    }

    /// Caption and name area only, for frames without readable text.
    /// The playing picture changes every moment.
    func captionHash() -> UInt64 {
        var hash: UInt64 = 1469598103934665603
        for y in stride(from: Int(0.62 * Double(h)), to: Int(0.88 * Double(h)), by: 7) {
            for x in stride(from: Int(0.04 * Double(w)), to: Int(0.74 * Double(w)), by: 7) {
                let i = (y * w + x) * 4
                hash ^= UInt64(data[i])
                hash &*= 1099511628211
                hash ^= UInt64(data[i + 1])
                hash &*= 1099511628211
            }
        }
        return hash
    }
}

func hid(_ px: Int, _ py: Int) -> (Int, Int) {
    let x = Int((Double(px) / 1170.0 * 65535.0).rounded())
    let y = Int((Double(py) / 2532.0 * 65535.0).rounded())
    return (x, y)
}

let ruKeys: [Character: (Int, Int)] = {
    let rows: [(Int, [(Character, Int)])] = [
        (1768, [("й", 90), ("ц", 167), ("у", 272), ("к", 376), ("е", 481), ("н", 585), ("г", 690), ("ш", 794), ("щ", 899), ("з", 1003), ("х", 1108)]),
        (1936, [("ф", 63), ("ы", 165), ("в", 271), ("а", 374), ("п", 481), ("р", 585), ("о", 687), ("л", 793), ("д", 898), ("ж", 1002), ("э", 1119)]),
        (2087, [("я", 165), ("ч", 271), ("с", 375), ("м", 481), ("и", 585), ("т", 688), ("ь", 789), ("б", 897), ("ю", 1006)])
    ]
    var map: [Character: (Int, Int)] = [:]
    for (y, keys) in rows {
        for (ch, x) in keys {
            map[ch] = hid(x, y)
        }
    }
    return map
}()

func plainQuery(_ text: String) -> String {
    // The keyboard has no ё and ъ of their own, search finds the words without them.
    text.lowercased()
        .replacingOccurrences(of: "ё", with: "е")
        .replacingOccurrences(of: "ъ", with: "ь")
        .split(whereSeparator: { $0.isWhitespace })
        .joined(separator: " ")
}

func typeRussian(_ word: String) -> String {
    var lines = ""
    for ch in word {
        guard let (x, y) = ch == " " ? hid(585, 2250) : ruKeys[ch] else { continue }
        let jx = x + Int.random(in: -40...40)
        let jy = y + Int.random(in: -30...30)
        lines += "tap \(jx) \(jy)\nsleep 0.07\n"
    }
    return lines
}

/// One line of text on the screen. x and y are its middle, from 0 to 1, y from the top.
struct Line {
    let text: String
    let x: Double
    let y: Double
    var plain: String { plainText(text) }
}

func plainText(_ text: String) -> String {
    text.lowercased().replacingOccurrences(of: "ё", with: "е").replacingOccurrences(of: "’", with: "'")
        .trimmingCharacters(in: .whitespaces)
}

func wordsOf(_ text: String) -> [String] {
    plainText(text).split(whereSeparator: { !$0.isLetter && !$0.isNumber }).map(String.init)
}

/// Old macOS versions do not read Russian. Then the run goes by counting posts.
let canRead: Bool = {
    let known = (try? VNRecognizeTextRequest().supportedRecognitionLanguages()) ?? []
    return known.contains("ru-RU")
}()

func readLines(_ cg: CGImage) -> [Line] {
    guard canRead else { return [] }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["ru-RU", "en-US"]
    request.usesLanguageCorrection = false
    do { try VNImageRequestHandler(cgImage: cg, options: [:]).perform([request]) } catch { return [] }
    // Vision counts from the bottom.
    return (request.results ?? []).compactMap { found in
        found.topCandidates(1).first.map {
            Line(text: $0.string, x: Double(found.boundingBox.midX), y: 1 - Double(found.boundingBox.midY))
        }
    }
}

enum Place: String {
    case feed = "лента"
    case reels = "рилс"
    case search = "поиск"

    var tab: String? {
        switch self {
        case .feed: return "tap 7800 60000\nsleep 1\n"
        case .reels: return "tap 19660 60000\nsleep 1.1\n"
        case .search: return nil
        }
    }
}

struct Screen {
    let lines: [Line]
    let hash: UInt64
    let heart: Bool

    init?(_ path: String, place: Place) {
        guard let cg = loadCG(path), let pixels = Pixels(cg) else { return nil }
        lines = readLines(cg)
        hash = pixels.captionHash()
        // In a feed post the heart is on the left under the picture, in a reel on the right.
        // Search opens both kinds.
        heart = (place != .reels && pixels.redHeart(x: 0.01...0.14, y: 0.08...0.93))
            || (place != .feed && pixels.redHeart(x: 0.84...0.99, y: 0.3...0.75))
    }

    func words(_ y: ClosedRange<Double>, maxX: Double = 1) -> [String] {
        lines.filter { y.contains($0.y) && $0.x <= maxX }.flatMap { wordsOf($0.text) }
    }

    var ad: Bool {
        lines.contains { ["реклама", "sponsored", "спонсируемая публикация"].contains($0.plain) }
    }

    /// Search results still on the screen: at least two of their tabs are in sight.
    var results: Bool {
        let tabs: Set = ["для вас", "аккаунты", "аудио", "теги", "места", "for you", "accounts", "audio", "tags", "places"]
        return lines.filter { $0.y < 0.22 && tabs.contains($0.plain) }.count >= 2
    }

    func samePost(as other: Screen, place: Place) -> Bool {
        // These stand on every reel and say nothing about which one it is.
        let common: Set = ["подписаться", "подписки", "follow", "following", "еще", "more", "аудио", "audio",
                           "оригинальное", "original", "нравится", "likes"]
        func marks(_ s: Screen) -> Set<String> {
            let all = place == .feed ? s.words(0.1...0.9) : s.words(0.6...0.91, maxX: 0.82)
            return Set(all.filter { $0.count > 2 && $0.contains { $0.isLetter } }).subtracting(common)
        }
        let a = marks(self)
        let b = marks(other)
        if a.count < 2 && b.count < 2 { return hash == other.hash }
        return Double(a.intersection(b).count) >= 0.6 * Double(a.union(b).count)
    }
}

enum Obstacle {
    case limited(String)
    case person(String)
    case popup(Line)
}

/// What stands over Instagram. Limits and checks are for the person: the run
/// stops there and presses nothing.
func obstacle(_ lines: [Line]) -> Obstacle? {
    let whole = Set(lines.map(\.plain))
    func has(_ options: String...) -> Bool { options.contains { whole.contains($0) } }
    let middle = lines.filter { $0.y > 0.06 && $0.y < 0.75 }

    let limits = ["попробуйте позже", "повторите попытку позже", "попробуйте еще раз позже", "действие заблокировано",
                  "мы ограничиваем", "try again later", "action blocked", "we limit how often"]
    if let line = middle.first(where: { line in limits.contains { line.plain.hasPrefix($0) } }),
       has("ок", "ok", "закрыть", "dismiss", "сообщить нам", "tell us", "отмена", "cancel") {
        return .limited("Instagram ограничил действия: «\(line.text)». Дай аккаунту отдохнуть, хотя бы сутки")
    }
    let checks = ["подтвердите, что это вы", "подтвердите, что вы человек", "подтвердите свой аккаунт",
                  "мы подозреваем автоматическ", "confirm it's you", "confirm you're human", "confirm your account",
                  "we suspect automated"]
    if let line = middle.first(where: { line in checks.contains { line.plain.contains($0) } }) {
        return .person("Instagram просит проверку: «\(line.text)». Открой телефон и пройди её сам")
    }
    if has("войти", "log in") && has("забыли пароль?", "forgot password?") {
        return .person("В Instagram не выполнен вход. Войди на телефоне и запусти ещё раз")
    }
    if whole.contains(where: { $0.hasPrefix("введите код-пароль") || $0.hasPrefix("enter passcode") }) {
        return .person("iPhone заблокирован. Разблокируй экран и запусти ещё раз")
    }
    let refuse: Set = ["не сейчас", "not now", "не разрешать", "запретить", "don't allow", "ask app not to track",
                       "попросить приложение не отслеживать"]
    return lines.first { refuse.contains($0.plain) }.map { .popup($0) }
}

/// Words the likes go by.
func topicWords(_ text: String) -> [String] {
    let empty: Set = ["и", "в", "во", "на", "с", "со", "к", "о", "об", "по", "из", "за", "для", "от", "до", "не", "как",
                      "что", "это", "или", "the", "and", "for", "of", "to", "in", "a", "how", "with"]
    var seen = Set<String>()
    return wordsOf(text).filter { !empty.contains($0) && seen.insert($0).inserted }
}

/// The topic word found on the screen. Endings may differ: «нейросети» meets «нейросетью».
func match(_ words: [String], topic: [String]) -> String? {
    topic.first { word in
        let slack = word.count >= 7 ? 2 : word.count >= 5 ? 1 : 0
        return words.contains { seen in
            if word.count < 4 { return seen == word }
            return seen.count <= word.count + 4 && seen.commonPrefix(with: word).count >= word.count - slack
        }
    }
}

func looksTyped(_ query: String, in field: String) -> Bool {
    // Recognition misses a letter now and then, so a long common piece is enough.
    let a = Array(plainQuery(query).filter { $0.isLetter })
    let b = Array(plainQuery(field).filter { $0.isLetter })
    guard !a.isEmpty, !b.isEmpty else { return false }
    var best = 0
    var row = [Int](repeating: 0, count: b.count + 1)
    for x in a {
        var diagonal = 0
        for j in 1...b.count {
            let up = row[j]
            row[j] = x == b[j - 1] ? diagonal + 1 : 0
            best = max(best, row[j])
            diagonal = up
        }
    }
    return best >= min(12, max(1, (a.count + 1) / 2))
}

func swipe() -> String {
    let x1 = Int.random(in: 24000...38000)
    let x2 = x1 + Int.random(in: -2200...2200)
    let y1 = Int.random(in: 40000...46000)
    let y2 = Int.random(in: 9000...16000)
    let steps = Int.random(in: 16...26)
    let d = Double.random(in: 0.32...0.48)
    return String(format: "drag %d %d %d %d %d %.2f\n", x1, y1, x2, y2, steps, d)
}

func likeTaps() -> String {
    let x = Int.random(in: 14000...38000)
    let y = Int.random(in: 17000...46000)
    let x2 = min(40000, x + Int.random(in: 50...260))
    let y2 = min(48000, y + Int.random(in: 40...200))
    return "tap \(x) \(y)\nsleep 0.09\ntap \(x2) \(y2)\nsleep 0.22\n"
}

func pause(_ range: ClosedRange<Double>) -> String {
    String(format: "sleep %.2f\n", Double.random(in: range))
}

struct Stats {
    var seen = 0
    var onTopic = 0
    var ads = 0
    var liked = 0
    var likesMissed = 0
}

func log(_ line: String) {
    print(line)
    fflush(stdout)
}

typealias IP = [UInt8]

struct End {
    let ip: IP
    let port: Int

    var text: String {
        if ip.count == 4 { return ip.map(String.init).joined(separator: ".") }
        return stride(from: 0, to: 16, by: 2).map { String(Int(ip[$0]) << 8 | Int(ip[$0 + 1]), radix: 16) }
            .joined(separator: ":")
    }

    /// Somewhere on the internet, not in the home network or on the phone itself.
    var isPublic: Bool {
        if ip.count == 16 { return ip[0] & 0xE0 == 0x20 || Array(ip.prefix(4)) == [0, 0x64, 0xFF, 0x9B] }
        switch (ip[0], ip[1]) {
        case (0, _), (10, _), (127, _), (169, 254), (172, 16...31), (192, 168), (100, 64...127), (224..., _): return false
        default: return true
        }
    }

    /// Networks announced by Meta (AS32934).
    var isMeta: Bool {
        if ip.count == 16 { return Array(ip.prefix(4)) == [0x2A, 0x03, 0x28, 0x80] }
        switch (ip[0], ip[1], ip[2]) {
        case (31, 13, 24...31), (31, 13, 64...127), (45, 64, 40...43), (57, 141, _), (57, 144...147, _),
             (66, 220, 144...159), (69, 63, 176...191), (69, 171, 224...255), (74, 119, 76...79),
             (102, 132, 96...111), (103, 4, 96...99), (129, 134, _), (157, 240, _), (163, 70, 128...255),
             (163, 77, 128...191), (173, 252, 64...127), (179, 60, 192...195), (185, 60, 216...219),
             (185, 89, 216...219), (204, 15, 20...23): return true
        default: return false
        }
    }
}

struct Packet {
    let process: String
    let interface: String
    let ends: [End]

    /// Wi-Fi, cable or cellular.
    var outside: Bool { interface.hasPrefix("en") || interface.hasPrefix("pdp_ip") }
    var inVPN: Bool { interface.hasPrefix("utun") || interface.hasPrefix("ipsec") || interface.hasPrefix("ppp") }
    var own: Bool { process == "Instagram" }
    var remote: End? {
        // With IPv6 both ends are public, the server is the one with the lower port.
        ends.filter(\.isPublic).min { $0.port < $1.port }
    }
}

/// Reads what `pymobiledevice3 pcap` prints: a line about the packet, then its bytes.
/// Only the addresses are looked at.
func readPackets(_ path: String) -> [Packet] {
    guard let file = FileManager.default.contents(atPath: path) else { return [] }
    var packets: [Packet] = []
    var process = ""
    var interface = ""
    var bytes: [UInt8] = []
    func finish() {
        defer { bytes = [] }
        if process.isEmpty { return }
        // Inside a VPN the bytes start differently, and who sent them is all that matters.
        let bare = Packet(process: process, interface: interface, ends: [])
        guard bare.outside else { return packets.append(bare) }
        guard bytes.count >= 38 else { return }
        // 14 bytes of Ethernet, then IP.
        let ip = Array(bytes[14...])
        let v6 = ip[0] >> 4 == 6
        let head = v6 ? 40 : Int(ip[0] & 15) * 4
        let kind = v6 ? ip[6] : ip[9]
        guard v6 || ip[0] >> 4 == 4, kind == 6 || kind == 17, ip.count >= head + 4 else { return }
        func end(_ at: Int, _ port: Int) -> End {
            End(ip: Array(ip[at..<(at + (v6 ? 16 : 4))]), port: Int(ip[head + port]) << 8 | Int(ip[head + port + 1]))
        }
        packets.append(Packet(process: process, interface: interface,
                              ends: v6 ? [end(8, 0), end(24, 2)] : [end(12, 0), end(16, 2)]))
    }
    for line in file.split(separator: 10) {
        if line.count > 9, line[line.startIndex + 8] == 58, line.starts(with: Data("000000".utf8)) {
            guard bytes.count < 80 else { continue }
            let text = String(decoding: line.dropFirst(10).prefix(49), as: UTF8.self)
            bytes += text.split(separator: " ").compactMap { UInt8($0, radix: 16) }
        } else if line.count < 300 {
            let text = String(decoding: line, as: UTF8.self)
            guard let from = text.range(of: "Process "), let to = text.range(of: "), Interface: "),
                  let pid = text.range(of: " (", options: .backwards, range: from.upperBound..<to.lowerBound)
            else { continue }
            finish()
            process = String(text[from.upperBound..<pid.lowerBound])
            interface = String(text[to.upperBound...].prefix { $0 != " " })
        }
    }
    finish()
    return packets
}

struct Proxy {
    let name: String
    let addresses: [IP]
    let port: Int?

    /// Takes "host:port". Nil when it is written some other way or the name is unknown.
    init?(_ text: String) {
        let parts = text.split(separator: ":", omittingEmptySubsequences: false).map(String.init)
        guard (1...2).contains(parts.count), !parts[0].isEmpty, !text.contains("@"), !text.contains("/") else { return nil }
        var number: Int?
        if parts.count == 2 {
            guard let given = Int(parts[1]), (1...65535).contains(given) else { return nil }
            number = given
        }
        func v4(_ text: String) -> IP? {
            let bytes = text.split(separator: ".", omittingEmptySubsequences: false).map { UInt8($0) }
            return bytes.count == 4 && !bytes.contains(nil) ? bytes.compactMap { $0 } : nil
        }
        name = text
        if let ip = v4(parts[0]) {
            addresses = [ip]
            port = nil
        } else {
            addresses = Host(name: parts[0]).addresses.compactMap(v4)
            guard !addresses.isEmpty else { return nil }
            // The phone may get another address for the same name. Then an unusual port tells it apart.
            port = number.flatMap { [80, 443].contains($0) ? nil : $0 }
        }
    }

    func isEnd(of packet: Packet) -> Bool {
        packet.ends.contains { end in
            // Cellular networks without IPv4 put the address into the last four bytes.
            addresses.contains(Array(end.ip.suffix(4))) || (port != nil && end.port == port)
        }
    }
}

enum Route {
    case direct(address: String, by: String)
    case proxied
    /// Instagram is in some VPN, but nobody talks to this proxy.
    case otherVPN
    /// Instagram itself is not in sight, though the proxy is in use.
    case unseen
    case silent
}

func route(_ packets: [Packet], _ proxy: Proxy) -> Route {
    let outside = packets.filter(\.outside)
    let toProxy = outside.filter(proxy.isEnd)
    let past = outside.filter { !proxy.isEnd(of: $0) }
    // A proxy app set to rules can let Instagram out by itself. Then its own packets go to Meta.
    let tunnels = Set(toProxy.filter { !$0.own }.map(\.process))
    let leaks = past.filter { packet in
        guard let remote = packet.remote else { return false }
        return packet.own || (tunnels.contains(packet.process) && remote.isMeta)
    }
    // One or two packets may be the end of an old connection.
    if leaks.count >= 3, let first = leaks.last, let remote = first.remote {
        return .direct(address: remote.text, by: first.process)
    }
    let inside = packets.contains { $0.own && $0.inVPN }
    if toProxy.filter(\.own).count >= 3 || (inside && toProxy.count >= 3) { return .proxied }
    if inside { return .otherVPN }
    return toProxy.count >= 3 ? .unseen : .silent
}

struct Plan {
    let feed: Int
    let reels: Int
    let search: Int
    let query: String
    let topic: [String]
    let byTopic: Bool
    let maxLikes: Int
    let proxy: Proxy?
}

final class Run {
    let phone: Phone
    let plan: Plan
    var stats = Stats()
    var likesOff = false
    var restarted = false
    var sinceCheck = 0
    var blindChecks = 0

    init(phone: Phone, plan: Plan) {
        self.phone = phone
        self.plan = plan
    }

    func leak(_ address: String, _ by: String) -> Halt {
        let closed = phone.closeInstagram() ? "Закрыл его" : "Закрой его сам"
        let how = by == "Instagram"
            ? "Включи прокси на iPhone, надёжнее приложением в режиме «всё через прокси»"
            : "Его выпускает само приложение прокси (\(by)): поставь в нём режим «всё через прокси»"
        return .proxy("Instagram ходит мимо прокси, напрямую на \(address). \(closed). \(how)")
    }

    /// Starts Instagram anew and looks where its packets go. Connections opened before
    /// the proxy was turned on would otherwise stay direct.
    func openThroughProxy(_ proxy: Proxy) throws {
        log("проверяю прокси \(proxy.name)")
        var last = Route.silent
        for _ in 1...3 {
            last = route(try phone.traffic {
                try phone.openInstagram(fresh: true)
                try phone.gestures("sleep 3\n")
            }, proxy)
            switch last {
            case .direct(let address, let by): throw leak(address, by)
            case .proxied:
                log("прокси работает: Instagram идёт через \(proxy.name)")
                return
            case .otherVPN, .unseen, .silent: continue
            }
        }
        switch last {
        case .unseen:
            // Direct packets are always visible. Three fresh starts without a single one mean a tunnel.
            log("прокси работает: мимо \(proxy.name) Instagram не ходит")
        case .otherVPN:
            _ = phone.closeInstagram()
            throw Halt.proxy("Instagram идёт через VPN, но не через \(proxy.name). Проверь адрес и режим «всё через прокси»")
        default:
            _ = phone.closeInstagram()
            throw Halt.proxy("Прокси не проверить: Instagram не выходит в сеть. Проверь, что прокси живой")
        }
    }

    /// Every fifth post the swipe goes with a look at the traffic: a proxy may drop mid-run.
    func swipeOn() throws {
        let move = { try self.phone.gestures(swipe() + "sleep 0.4\n") }
        sinceCheck += 1
        guard let proxy = plan.proxy, sinceCheck >= 5 else { return try move() }
        switch route(try phone.traffic(during: move), proxy) {
        case .direct(let address, let by):
            throw leak(address, by)
        case .proxied, .unseen:
            sinceCheck = 0
            blindChecks = 0
        case .otherVPN, .silent:
            // The next post may have been loaded in advance, so look again right away.
            blindChecks += 1
            if blindChecks == 4 {
                _ = phone.closeInstagram()
                throw Halt.proxy("Прокси \(proxy.name) пропал: соединений с ним больше нет")
            }
        }
    }

    /// A fresh look at the screen, with whatever Instagram put on top already closed.
    func look(_ label: String, _ place: Place) throws -> Screen {
        for _ in 1...4 {
            try phone.shoot()
            keepFrame(label)
            guard let screen = Screen(shotPath, place: place) else { throw Halt.phone("снимок экрана не читается") }
            switch obstacle(screen.lines) {
            case nil:
                return screen
            case .limited(let why):
                throw Halt.limited(why)
            case .person(let why):
                throw Halt.person(why)
            case .popup(let button):
                log("закрываю окно: «\(button.text)»")
                try phone.gestures("tap \(Int(button.x * 65535)) \(Int(button.y * 65535))\nsleep 0.8\n")
            }
        }
        throw Halt.person("Окно поверх Instagram не закрывается. Закрой его на телефоне")
    }

    /// Likes one post. Returns the screen after it, or nil when there was nothing to press.
    func like(_ name: String, _ screen: Screen, _ place: Place, why: String) throws -> Screen? {
        if screen.heart {
            log("\(name): \(why), уже с лайком")
            return nil
        }
        if likesOff || stats.liked >= plan.maxLikes {
            log("\(name): \(why), без лайка")
            return nil
        }
        try phone.gestures(likeTaps() + "sleep 0.5\n")
        var after = try look("\(name) после лайка", place)
        // Something red in the video can merge with the heart. A moment later it has moved on.
        if !after.heart { after = try look("\(name) после лайка, ещё раз", place) }
        if after.heart {
            stats.liked += 1
            stats.likesMissed = 0
            log("\(name): \(why), лайк")
            if stats.liked == plan.maxLikes { log("лайков уже \(stats.liked), это предел, дальше только смотрю") }
        } else {
            stats.likesMissed += 1
            log("\(name): \(why), лайк не встал")
            // Instagram can drop likes without a word. Pressing on would only make it worse.
            if stats.likesMissed == 3 {
                likesOff = true
                log("три лайка подряд не встали, дальше только смотрю")
            }
        }
        return after
    }

    func collect(_ place: Place, goal: Int) throws {
        var got = 0
        var stuck = 0
        var ads = 0
        var last: Screen?
        while got < goal {
            let screen = try look("\(place.rawValue) \(got + 1)", place)
            if let last, screen.samePost(as: last, place: place) {
                stuck += 1
                if stuck <= 2 {
                    log("тот же пост, листаю сильнее")
                    try phone.gestures("drag 30000 54000 32000 6000 22 0.30\nsleep 0.8\n")
                } else if stuck == 3, let tab = place.tab {
                    log("не листается, захожу на вкладку заново")
                    try phone.gestures(tab)
                } else if stuck == 4, let tab = place.tab, !restarted {
                    log("не листается, перезапускаю Instagram")
                    restarted = true
                    try phone.openInstagram(fresh: true)
                    try phone.gestures("sleep 2.5\n" + tab)
                } else {
                    log("\(place.rawValue): дальше не листается, посмотрел \(got) из \(goal)")
                    return
                }
                continue
            }
            stuck = 0
            last = screen
            if screen.ad {
                ads += 1
                stats.ads += 1
                log("реклама, пропускаю")
                if ads > goal + 5 {
                    log("\(place.rawValue): одна реклама, посмотрел \(got) из \(goal)")
                    return
                }
                try phone.gestures(pause(0.5...1) + swipe())
                continue
            }
            got += 1
            stats.seen += 1
            let name = "\(place.rawValue) \(got)"
            let found = match(screen.words(0.08...0.91), topic: plan.topic)
            if found != nil { stats.onTopic += 1 }
            let third = got % 3 == 0
            var why: String?
            if plan.byTopic {
                // Everything in search is close to the topic already, the caption may just not say so.
                why = found.map { "по теме «\($0)»" } ?? (place == .search && third ? "третий в поиске" : nil)
            } else if third {
                why = "третий"
            }
            // Watching to the end is a stronger sign of interest than a like.
            try phone.gestures(found != nil ? pause(4...7) : pause(1.15...2.4))
            if let why {
                if let after = try like(name, screen, place, why: why) { last = after }
            } else {
                log("\(name): \(plan.byTopic ? "не по теме" : "не третий")")
            }
            try swipeOn()
        }
    }

    /// Types the words and opens the first result. False when that did not work out.
    func openSearch() throws -> Bool {
        log("поиск: \(plan.query)")
        try phone.gestures("tap 45880 60000\nsleep 0.9\n")
        _ = try look("поиск", .search)
        var typed = !canRead
        // Which layout is on is not visible from here. Three taps select the old text,
        // the globe switches the layout, so another round simply types over.
        for round in 1...3 {
            let field = "tap 20000 5200\nsleep 0.15\ntap 20000 5200\nsleep 0.15\ntap 20000 5200\nsleep 0.25\n"
            try phone.gestures(field + "tap 7114 62403\nsleep 0.3\n" + typeRussian(plan.query) + "sleep 0.25\n")
            let screen = try look("поиск: слова", .search)
            if !canRead { break }
            let text = screen.lines.filter { $0.y > 0.05 && $0.y < 0.12 }.map(\.text).joined(separator: " ")
            typed = looksTyped(plan.query, in: text)
            if typed { break }
            log("поиск: попытка \(round), в поле «\(text)», меняю раскладку")
        }
        guard typed else {
            log("поиск пропускаю: слова не набрались. Нужна русская раскладка на iPhone")
            return false
        }
        try phone.gestures("tap 56550 58250\nsleep 1.4\n")
        for y in [18000, 32000] {
            try phone.gestures("tap 16245 \(y)\nsleep 1.2\n")
            if try !look("поиск: результат", .search).results {
                log("поиск: слова набраны, пост открыт")
                return true
            }
        }
        log("поиск пропускаю: ни один результат не открылся")
        return false
    }

    /// Returns false when a part was skipped.
    func go() throws -> Bool {
        log("подключаюсь к телефону")
        try phone.connect()
        if let proxy = plan.proxy {
            try openThroughProxy(proxy)
        } else {
            log("открываю Instagram")
            try phone.openInstagram()
            try phone.gestures("sleep 1.2\n")
        }
        for (place, goal) in [(Place.feed, plan.feed), (.reels, plan.reels)] where goal > 0 {
            log(place == .feed ? "лента" : "рилсы")
            try phone.gestures(place.tab ?? "")
            try collect(place, goal: goal)
        }
        var whole = true
        if plan.search > 0 {
            whole = try openSearch()
            if whole { try collect(.search, goal: plan.search) }
        }
        try leave()
        return whole
    }

    /// A reel left open keeps playing, so the run ends on the feed.
    func leave() throws {
        let before = try look("перед выходом", .reels)
        for _ in 1...2 {
            try phone.gestures(Place.feed.tab ?? "")
            if try !look("после выхода", .reels).samePost(as: before, place: .reels) { break }
        }
        log("ушёл на ленту")
    }
}

func main() -> Int32 {
    let args = CommandLine.arguments
    func value(_ name: String) -> String? {
        guard let i = args.firstIndex(of: name), i + 1 < args.count else { return nil }
        return args[i + 1]
    }
    func asked(_ name: String) -> Int? {
        value(name).flatMap { Int($0) }.map { max($0, 0) }
    }
    var rsd: (String, String)?
    if let ri = args.firstIndex(of: "--rsd"), ri + 2 < args.count {
        rsd = (args[ri + 1], args[ri + 2])
    }
    let cap = max(asked("--upto") ?? 5, 1)
    let query = plainQuery(value("--query") ?? "нейросети")
    let given = topicWords(value("--topic") ?? "")
    let topic = given.isEmpty ? topicWords(query) : given
    let byTopic = value("--likes") != "third" && canRead && !topic.isEmpty
    var proxy: Proxy?
    if let given = value("--proxy") {
        proxy = Proxy(given)
        if proxy == nil {
            log("СТОП: адрес прокси не подошёл. Нужен хост:порт без логина и пароля, и чтобы такой хост существовал")
            return 2
        }
    }
    // Checks the proxy and does nothing else.
    let proxyOnly = args.contains("--proxy-only")
    let plan = Plan(
        feed: asked("--feed") ?? Int.random(in: 1...cap),
        reels: asked("--reels") ?? Int.random(in: 1...cap),
        search: asked("--search") ?? Int.random(in: 1...cap),
        query: query, topic: topic, byTopic: byTopic, maxLikes: asked("--max-likes") ?? 10, proxy: proxy
    )
    if !proxyOnly && plan.search > 0 && (query.isEmpty || query.contains { $0 != " " && ruKeys[$0] == nil }) {
        log("СТОП: в словах поиска только русские буквы и пробелы, а пришло «\(query)»")
        return 2
    }

    stopOnSignals()
    if proxyOnly, let proxy {
        let phone = Phone(udid: value("--udid"), rsd: rsd)
        defer { phone.closeTunnel() }
        do {
            try phone.connect()
            try Run(phone: phone, plan: plan).openThroughProxy(proxy)
            return 0
        } catch {
            log("СТОП: \((error as? Halt)?.reason ?? String(describing: error))")
            return (error as? Halt)?.code ?? 1
        }
    }
    resetFrames()
    log("старт: лента \(plan.feed), рилсы \(plan.reels), поиск \(plan.search)")
    log(byTopic ? "лайки по теме: \(topic.joined(separator: ", ")), не больше \(plan.maxLikes)"
        : "лайк на каждый третий, не больше \(plan.maxLikes)")
    if !canRead { log("этот macOS не читает русский текст с кадра: тему, рекламу и окна Instagram не увижу") }

    let phone = Phone(udid: value("--udid"), rsd: rsd)
    defer { phone.closeTunnel() }
    let run = Run(phone: phone, plan: plan)
    func total(_ head: String) {
        let s = run.stats
        log("\(head): посмотрел \(s.seen), по теме \(s.onTopic), лайков \(s.liked), рекламы \(s.ads)")
    }
    do {
        let whole = try run.go()
        total(whole ? "готово" : "готово без поиска")
        return whole ? 0 : 5
    } catch {
        total("прервано")
        // The page shows the last line as the result.
        log("СТОП: \((error as? Halt)?.reason ?? String(describing: error))")
        return (error as? Halt)?.code ?? 1
    }
}

exit(main())
