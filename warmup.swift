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
var frameNo = 0

// Plain pids, because the signal handler may touch nothing heavier.
var tunnelPid: Int32 = 0
var childPid: Int32 = 0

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
    p.waitUntilExit()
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
    _ = FileManager.default.createFile(atPath: path, contents: nil)
    return FileHandle(forWritingAtPath: path)
}

func waitFor(_ p: Process, seconds: Double) -> Bool {
    let end = Date().addingTimeInterval(seconds)
    while p.isRunning {
        if Date() > end { return false }
        usleep(20_000)
    }
    return true
}

func lastWords(_ path: String) -> String {
    // The error box ends with a border, so take the last line with letters in it.
    let text = (try? String(contentsOfFile: path, encoding: .utf8)) ?? ""
    let line = text.split(separator: "\n").last { $0.contains { $0.isLetter } }
    return line.map { $0.trimmingCharacters(in: CharacterSet(charactersIn: " │|\r\t")) } ?? ""
}

final class Phone {
    let udid: String?
    let ownTunnel: Bool
    var host = ""
    var port = ""
    var tunnel: Process?
    var problem = ""

    init(udid: String?, rsd: (String, String)?) {
        self.udid = udid
        ownTunnel = rsd == nil
        if let rsd {
            host = rsd.0
            port = rsd.1
        }
    }

    func rsdArgs() -> [String] { ["--rsd", host, port] }

    func openTunnel() -> Bool {
        guard ownTunnel else { return true }
        closeTunnel()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: pmd)
        p.arguments = ["remote", "start-tunnel", "--native", "--script-mode", "-t", "usb"]
            + (udid.map { ["--udid", $0] } ?? [])
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = emptyFile(tunnelPath)
        p.standardError = emptyFile(errPath)
        do { try p.run() } catch {
            problem = "не запустился \(pmd)"
            return false
        }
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
                    return true
                }
            }
            if !p.isRunning { break }
            usleep(50_000)
        }
        let words = lastWords(errPath)
        problem = words.isEmpty ? "телефон по кабелю не ответил" : words
        closeTunnel()
        return false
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

    private func once(_ args: [String], stdin: String?, timeout: Double) -> Bool {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: pmd)
        p.arguments = args + rsdArgs()
        p.standardOutput = FileHandle.nullDevice
        p.standardError = emptyFile(errPath)
        let input = Pipe()
        if stdin == nil {
            p.standardInput = FileHandle.nullDevice
        } else {
            p.standardInput = input
        }
        do { try p.run() } catch {
            problem = "не запустился \(pmd)"
            return false
        }
        childPid = p.processIdentifier
        defer { childPid = 0 }
        if let stdin {
            try? input.fileHandleForWriting.write(contentsOf: Data(stdin.utf8))
            try? input.fileHandleForWriting.close()
        }
        guard waitFor(p, seconds: timeout) else {
            p.terminate()
            if !waitFor(p, seconds: 2) { kill(p.processIdentifier, SIGKILL) }
            problem = "телефон не ответил за \(Int(timeout)) с"
            return false
        }
        if p.terminationStatus == 0 { return true }
        let words = lastWords(errPath)
        problem = words.isEmpty ? "команда закончилась с кодом \(p.terminationStatus)" : words
        return false
    }

    /// The Mac itself can take the tunnel away mid-run, so one failure
    /// means a fresh tunnel and one more try.
    func run(_ args: [String], stdin: String? = nil, timeout: Double = 60) -> Bool {
        if once(args, stdin: stdin, timeout: timeout) { return true }
        guard ownTunnel else { return false }
        log("связь сбилась (\(problem)), подключаюсь ещё раз")
        guard openTunnel() else { return false }
        return once(args, stdin: stdin, timeout: timeout)
    }

    func shoot() -> Bool {
        // An old picture must not pass for a new one.
        try? FileManager.default.removeItem(atPath: shotPath)
        guard run(["developer", "dvt", "screenshot", shotPath]) else { return false }
        let size = (try? FileManager.default.attributesOfItem(atPath: shotPath)[.size] as? NSNumber)?.intValue ?? 0
        if size <= 10_000 { problem = "снимок пустой" }
        return size > 10_000
    }

    func gestures(_ script: String) -> Bool {
        run(["developer", "core-device", "universal-hid-service", "session"], stdin: script)
    }

    func openInstagram() -> Bool {
        run(["developer", "dvt", "launch", "--no-kill-existing", "com.burbn.instagram"])
    }
}

func loadCG(_ path: String) -> CGImage? {
    guard let img = NSImage(contentsOfFile: path) else { return nil }
    var rect = NSRect(origin: .zero, size: img.size)
    return img.cgImage(forProposedRect: &rect, context: nil, hints: nil)
}

func imageBytes(_ path: String) -> (data: [UInt8], w: Int, h: Int)? {
    guard let cg = loadCG(path) else { return nil }
    let w = cg.width
    let h = cg.height
    var data = [UInt8](repeating: 0, count: w * h * 4)
    let space = CGColorSpaceCreateDeviceRGB()
    let ok = data.withUnsafeMutableBytes { raw -> Bool in
        guard let ctx = CGContext(
            data: raw.baseAddress,
            width: w,
            height: h,
            bitsPerComponent: 8,
            bytesPerRow: w * 4,
            space: space,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { return false }
        ctx.draw(cg, in: CGRect(x: 0, y: 0, width: w, height: h))
        return true
    }
    return ok ? (data, w, h) : nil
}

func redPixels(_ path: String, fx: CGFloat, fy: CGFloat, fw: CGFloat, fh: CGFloat) -> Int {
    guard let (data, w, h) = imageBytes(path) else { return 0 }
    let x0 = max(0, Int(fx * CGFloat(w)))
    let y0 = max(0, Int(fy * CGFloat(h)))
    let x1 = min(w, x0 + Int(fw * CGFloat(w)))
    let y1 = min(h, y0 + Int(fh * CGFloat(h)))
    var n = 0
    var y = y0
    while y < y1 {
        var x = x0
        while x < x1 {
            let i = (y * w + x) * 4
            let r = Int(data[i])
            let g = Int(data[i + 1])
            let b = Int(data[i + 2])
            if r > 190 && g < 90 && b < 110 && r > g + 80 { n += 1 }
            x += 1
        }
        y += 1
    }
    // Limits below were picked on a 1170 px wide screen.
    let scale = 1170.0 / Double(w)
    return Int(Double(n) * scale * scale)
}

func heartRed(_ path: String, reel: Bool) -> Bool {
    if reel {
        return redPixels(path, fx: 0.87, fy: 0.39, fw: 0.11, fh: 0.08) > 200
    }
    return redPixels(path, fx: 0.02, fy: 0.83, fw: 0.09, fh: 0.05) > 200
}

func frameHash(_ path: String) -> UInt64 {
    // Caption and name only. The playing picture changes every moment,
    // so a whole-frame hash treated one looping reel as a new post.
    guard let (data, w, h) = imageBytes(path) else { return 0 }
    var hash: UInt64 = 1469598103934665603
    let boxes = [(0.04, 0.62, 0.70, 0.12), (0.04, 0.74, 0.72, 0.14)]
    for (fx, fy, fw, fh) in boxes {
        let x0 = max(0, Int(fx * Double(w)))
        let y0 = max(0, Int(fy * Double(h)))
        let x1 = min(w, x0 + Int(fw * Double(w)))
        let y1 = min(h, y0 + Int(fh * Double(h)))
        var y = y0
        while y < y1 {
            var x = x0
            while x < x1 {
                let o = (y * w + x) * 4
                if o + 1 < data.count {
                    hash ^= UInt64(data[o])
                    hash &*= 1099511628211
                    hash ^= UInt64(data[o + 1])
                    hash &*= 1099511628211
                }
                x += 7
            }
            y += 7
        }
    }
    return hash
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

/// Text in the search field, or nil when this macOS cannot read Russian.
func searchFieldText(_ path: String) -> String? {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    guard let known = try? request.supportedRecognitionLanguages(), known.contains("ru-RU"),
          let cg = loadCG(path) else { return nil }
    request.recognitionLanguages = ["ru-RU", "en-US"]
    request.usesLanguageCorrection = false
    do { try VNImageRequestHandler(cgImage: cg, options: [:]).perform([request]) } catch { return nil }
    // Vision counts from the bottom. The field sits about 8% below the top.
    return (request.results ?? [])
        .filter { $0.boundingBox.midY > 0.88 && $0.boundingBox.midY < 0.95 }
        .compactMap { $0.topCandidates(1).first?.string }
        .joined(separator: " ")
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

func dwell() -> String {
    String(format: "sleep %.2f\n", Double.random(in: 1.15...2.4))
}

struct Stats {
    var seen = 0
    var liked: [String] = []
    var skipped: [String] = []
}

func log(_ line: String) {
    print(line)
    fflush(stdout)
}

func main() -> Int32 {
    let args = CommandLine.arguments
    func value(_ name: String) -> String? {
        guard let i = args.firstIndex(of: name), i + 1 < args.count else { return nil }
        return args[i + 1]
    }
    var rsd: (String, String)?
    if let ri = args.firstIndex(of: "--rsd"), ri + 2 < args.count {
        rsd = (args[ri + 1], args[ri + 2])
    }
    func asked(_ name: String) -> Int? {
        value(name).flatMap { Int($0) }.map { max($0, 0) }
    }
    let query = plainQuery(value("--query") ?? "нейросети")
    let cap = max(asked("--upto") ?? 5, 1)
    let feedN = asked("--feed") ?? Int.random(in: 1...cap)
    let reelsN = asked("--reels") ?? Int.random(in: 1...cap)
    let searchN = asked("--search") ?? Int.random(in: 1...cap)

    if searchN > 0 && (query.isEmpty || query.contains { $0 != " " && ruKeys[$0] == nil }) {
        log("СТОП слова поиска: только русские буквы и пробелы, а пришло «\(query)»")
        return 2
    }

    stopOnSignals()
    resetFrames()
    log("старт: лента \(feedN), рилсы \(reelsN), поиск \(searchN), слова \(query)")
    let phone = Phone(udid: value("--udid"), rsd: rsd)
    defer { phone.closeTunnel() }
    func stop(_ what: String) -> Int32 {
        log("СТОП \(what): \(phone.problem)")
        return 1
    }
    guard phone.openTunnel() else { return stop("нет связи с телефоном") }
    log("открываю Instagram")
    // Without this check the taps would land in whatever app is on the screen.
    guard phone.openInstagram() else { return stop("Instagram не открылся") }
    guard phone.gestures("sleep 1.2\n") else { return stop("жесты не проходят") }

    var stats = Stats()
    var lastHash: UInt64 = 0

    func watch(place: String, index: Int) -> Bool {
        guard phone.shoot() else { return false }
        keepFrame("\(place) \(index)")
        let hash = frameHash(shotPath)
        if hash != 0 && hash == lastHash {
            log("тот же кадр, листаю дальше")
            return phone.gestures("drag 30000 58000 32000 6000 22 0.34\nsleep 0.6\n")
        }
        lastHash = hash
        stats.seen += 1
        let reel = place != "лента"
        let already = heartRed(shotPath, reel: reel) || heartRed(shotPath, reel: !reel)
        let due = index % 3 == 0
        if due && !already {
            guard phone.gestures(dwell() + likeTaps()) else { return false }
            guard phone.shoot() else { return false }
            keepFrame("\(place) \(index) после лайка")
            lastHash = frameHash(shotPath)
            let burst = redPixels(shotPath, fx: 0.38, fy: 0.34, fw: 0.24, fh: 0.18) > 350
            if burst || heartRed(shotPath, reel: true) || heartRed(shotPath, reel: false) {
                stats.liked.append("\(place) \(index)")
                log("лайк \(place) \(index)")
            } else {
                stats.skipped.append("\(place) \(index): сердце не красное")
                log("мимо \(place) \(index) сердце не красное")
            }
            return phone.gestures(swipe())
        } else {
            let why = already ? "уже красное" : "не третий"
            stats.skipped.append("\(place) \(index): \(why)")
            log("мимо \(place) \(index) \(why)")
            return phone.gestures(dwell() + swipe())
        }
    }

    func collect(_ place: String, _ goal: Int) -> Bool {
        var same = 0
        var got = 0
        while got < goal && same < 4 {
            let before = stats.seen
            if !watch(place: place, index: got + 1) { return false }
            if stats.seen == before {
                same += 1
            } else {
                same = 0
                got += 1
            }
        }
        if got < goal { log("\(place): новых кадров нет, посмотрел \(got) из \(goal)") }
        return true
    }

    if feedN > 0 {
        log("лента")
        guard phone.gestures("tap 7800 60000\nsleep 0.8\n"), collect("лента", feedN) else {
            return stop("лента")
        }
    }

    if reelsN > 0 {
        log("рилсы")
        guard phone.gestures("tap 19660 60000\nsleep 1.1\n"), collect("рилс", reelsN) else {
            return stop("рилсы")
        }
    }

    var searchMissed = false
    if searchN > 0 {
        log("поиск \(query)")
        guard phone.gestures("tap 45880 60000\nsleep 0.7\n") else { return stop("поиск") }
        var typed = false
        // Which layout is on is not visible from here. Three taps select the old text,
        // the globe switches the layout, so another round simply types over.
        for round in 1...3 where !typed {
            let field = "tap 20000 5200\nsleep 0.15\ntap 20000 5200\nsleep 0.15\ntap 20000 5200\nsleep 0.25\n"
            let globe = "tap 7114 62403\nsleep 0.3\n"
            guard phone.gestures(field + globe + typeRussian(query) + "sleep 0.25\n"), phone.shoot() else {
                return stop("поиск")
            }
            keepFrame("поиск: слова")
            guard let text = searchFieldText(shotPath) else {
                log("поиск: этот Mac не читает русский текст с кадра, слова не проверил")
                typed = true
                break
            }
            typed = looksTyped(query, in: text)
            if !typed { log("поиск: попытка \(round), в поле «\(text)», меняю раскладку") }
        }
        if typed {
            guard phone.gestures("tap 56550 58250\nsleep 1.1\ntap 16245 18000\nsleep 1.2\n") else {
                return stop("поиск")
            }
            log("поиск: слова набраны, открыт первый кадр")
            guard collect("поиск", searchN) else { return stop("поиск") }
        } else {
            searchMissed = true
            log("поиск пропускаю: слова не набрались. Нужна русская раскладка на iPhone")
        }
    }

    var stuck: UInt64 = 0
    if phone.shoot() {
        keepFrame("перед выходом")
        stuck = frameHash(shotPath)
    }
    guard phone.gestures("tap 7800 60000\nsleep 0.8\n") else { return stop("не ушёл с ролика") }
    if phone.shoot() {
        keepFrame("после выхода")
        let after = frameHash(shotPath)
        if stuck != 0 && after == stuck {
            log("всё ещё тот же экран, жму ленту ещё раз")
            _ = phone.gestures("tap 7800 60000\nsleep 0.8\n")
            if phone.shoot() { keepFrame("выход ещё раз") }
        }
    }
    log("ушёл с ролика на ленту")

    for line in stats.liked { log("ЛАЙК \(line)") }
    for line in stats.skipped { log("МИМО \(line)") }
    log("\(searchMissed ? "поиск не вышел," : "готово") посмотрел \(stats.seen), лайков \(stats.liked.count)")
    return searchMissed ? 1 : 0
}

exit(main())
