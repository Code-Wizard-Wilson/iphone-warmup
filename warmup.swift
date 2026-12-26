import AppKit
import Foundation

let pmd = "/Library/Frameworks/Python.framework/Versions/3.12/bin/pymobiledevice3"
let shotPath = "/tmp/warmup-frame.png"
let framesDir = "/tmp/warmup-frames"
var frameNo = 0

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

struct Phone {
    let host: String
    let port: String

    func rsdArgs() -> [String] { ["--rsd", host, port] }

    @discardableResult
    func run(_ args: [String], stdin: String? = nil) -> Int32 {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: pmd)
        p.arguments = args
        let err = Pipe()
        p.standardError = err
        p.standardOutput = FileHandle.nullDevice
        if let stdin {
            let input = Pipe()
            p.standardInput = input
            do { try p.run() } catch { return 1 }
            input.fileHandleForWriting.write(Data(stdin.utf8))
            input.fileHandleForWriting.closeFile()
        } else {
            do { try p.run() } catch { return 1 }
        }
        p.waitUntilExit()
        return p.terminationStatus
    }

    func shoot() -> Bool {
        let code = run(["developer", "dvt", "screenshot"] + rsdArgs() + [shotPath])
        guard code == 0 else { return false }
        var isDir: ObjCBool = false
        guard FileManager.default.fileExists(atPath: shotPath, isDirectory: &isDir), !isDir.boolValue else {
            return false
        }
        return ((try? FileManager.default.attributesOfItem(atPath: shotPath)[.size] as? NSNumber)?.intValue ?? 0) > 10_000
    }

    func gestures(_ script: String) -> Bool {
        run(["developer", "core-device", "universal-hid-service", "session"] + rsdArgs(), stdin: script) == 0
    }

    func openInstagram(reset: Bool) {
        var args = ["developer", "dvt", "launch"]
        if !reset { args.append("--no-kill-existing") }
        _ = run(args + rsdArgs() + ["com.burbn.instagram"])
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
    return n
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

func typeRussian(_ word: String) -> String {
    var lines = ""
    for ch in word {
        guard let (x, y) = ruKeys[ch] else { continue }
        let jx = x + Int.random(in: -40...40)
        let jy = y + Int.random(in: -30...30)
        lines += "tap \(jx) \(jy)\nsleep 0.07\n"
    }
    return lines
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

func main() {
    let args = CommandLine.arguments
    let startedTunnel: Process?
    let host: String
    let port: String
    if let ri = args.firstIndex(of: "--rsd"), ri + 2 < args.count {
        startedTunnel = nil
        host = args[ri + 1]
        port = args[ri + 2]
    } else {
        let tunnel = Process()
        tunnel.executableURL = URL(fileURLWithPath: pmd)
        tunnel.arguments = ["remote", "start-tunnel", "--native", "--script-mode", "-t", "usb"]
        let out = Pipe()
        tunnel.standardOutput = out
        tunnel.standardError = FileHandle.nullDevice
        do { try tunnel.run() } catch {
            fputs("не удалось связаться с телефоном\n", stderr)
            exit(1)
        }
        let handle = out.fileHandleForReading
        var line = Data()
        while true {
            let chunk = handle.readData(ofLength: 1)
            if chunk.isEmpty { break }
            if chunk[0] == 10 { break }
            line.append(chunk)
        }
        let parts = String(data: line, encoding: .utf8)?.split(separator: " ").map(String.init) ?? []
        guard parts.count >= 2 else {
            tunnel.terminate()
            fputs("телефон по кабелю не ответил\n", stderr)
            exit(1)
        }
        startedTunnel = tunnel
        host = parts[0]
        port = parts[1]
    }
    defer { startedTunnel?.terminate() }
    let phone = Phone(host: host, port: port)
    func asked(_ name: String) -> Int? {
        guard let i = args.firstIndex(of: name), i + 1 < args.count, let n = Int(args[i + 1]) else {
            return nil
        }
        return max(n, 0)
    }
    var query = "нейросети"
    if let qi = args.firstIndex(of: "--query"), qi + 1 < args.count {
        query = args[qi + 1]
    }
    let cap = max(asked("--upto") ?? 5, 1)
    let feedN = asked("--feed") ?? Int.random(in: 1...cap)
    let reelsN = asked("--reels") ?? Int.random(in: 1...cap)
    let searchN = asked("--search") ?? Int.random(in: 1...cap)

    resetFrames()
    log("старт: лента \(feedN), рилсы \(reelsN), поиск \(searchN), слова \(query)")
    log("открываю Instagram")
    phone.openInstagram(reset: false)
    _ = phone.gestures("sleep 1.2\n")

    var stats = Stats()
    var lastHash: UInt64 = 0

    func watch(place: String, index: Int) -> Bool {
        guard phone.shoot() else {
            log("СТОП кадр не снялся")
            return false
        }
        keepFrame("\(place) \(index)")
        let hash = frameHash(shotPath)
        if hash != 0 && hash == lastHash {
            log("тот же кадр, листаю дальше")
            _ = phone.gestures("drag 30000 58000 32000 6000 22 0.34\nsleep 0.6\n")
            return true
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
            _ = phone.gestures(swipe())
        } else {
            let why = already ? "уже красное" : "не третий"
            stats.skipped.append("\(place) \(index): \(why)")
            log("мимо \(place) \(index) \(why)")
            _ = phone.gestures(dwell() + swipe())
        }
        return true
    }

    func collect(_ place: String, _ goal: Int) {
        var same = 0
        var got = 0
        while got < goal && same < 4 {
            let before = stats.seen
            if !watch(place: place, index: got + 1) { break }
            if stats.seen == before {
                same += 1
            } else {
                same = 0
                got += 1
            }
        }
    }

    if feedN > 0 {
        log("лента")
        _ = phone.gestures("tap 7800 60000\nsleep 0.8\n")
        collect("лента", feedN)
    }

    if reelsN > 0 {
        log("рилсы")
        _ = phone.gestures("tap 19660 60000\nsleep 1.1\n")
        collect("рилс", reelsN)
    }

    if searchN > 0 {
    log("поиск \(query)")
    var typing = "tap 45880 60000\nsleep 0.7\ntap 20000 5200\nsleep 0.15\ntap 20000 5200\nsleep 0.15\ntap 20000 5200\nsleep 0.25\ntap 7114 62403\nsleep 0.3\n"
    typing += typeRussian(query)
    typing += "sleep 0.25\ntap 56550 58250\nsleep 1.1\n"
    _ = phone.gestures(typing + "tap 16245 18000\nsleep 1.2\n")
    log("поиск: клавиши нажаты, открыт первый кадр")
    collect("поиск", searchN)
    }

    var stuck: UInt64 = 0
    if phone.shoot() {
        keepFrame("перед выходом")
        stuck = frameHash(shotPath)
    }
    _ = phone.gestures("tap 7800 60000\nsleep 0.8\n")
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

    log("готово посмотрел \(stats.seen), лайков \(stats.liked.count)")
    for line in stats.liked { log("ЛАЙК \(line)") }
    for line in stats.skipped { log("МИМО \(line)") }
}

main()
