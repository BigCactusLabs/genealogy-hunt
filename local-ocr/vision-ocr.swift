import Foundation
import Vision
import CoreGraphics
import ImageIO
import UniformTypeIdentifiers

struct Box: Codable {
    let text: String
    let confidence: Float
    // Normalized top-left coordinates [0..1]
    let x: Double
    let y: Double
    let w: Double
    let h: Double
}

struct PageResult: Codable {
    let file: String
    let page: Int
    let width: Int
    let height: Int
    let elapsed_ms: Int
    let text: String
    let blocks: [Box]
    let matches: [Box]?
    let crops: [String]?
}

struct Config {
    var fast = false
    var jsonOutput = false
    var grepPattern: String? = nil
    var cropDir: String? = nil
    var cropPad: Double = 0.04
    var pdfDpi: CGFloat = 200.0
    var maxDim: Int = 3200
    var jobs: Int = 4
    var inputs: [String] = []
}

func parseArgs() -> Config {
    var cfg = Config()
    let args = Array(CommandLine.arguments.dropFirst())
    var i = 0
    while i < args.count {
        let a = args[i]
        switch a {
        case "--fast":
            cfg.fast = true
        case "--json":
            cfg.jsonOutput = true
        case "--grep":
            i += 1
            if i < args.count { cfg.grepPattern = args[i] }
        case "--crop":
            i += 1
            if i < args.count { cfg.cropDir = args[i] }
        case "--pad":
            i += 1
            if i < args.count, let v = Double(args[i]) { cfg.cropPad = v }
        case "--dpi":
            i += 1
            if i < args.count, let v = Double(args[i]) { cfg.pdfDpi = CGFloat(v) }
        case "--max-dim":
            i += 1
            if i < args.count, let v = Int(args[i]), v >= 0 { cfg.maxDim = v }
        case "--jobs", "-j":
            i += 1
            if i < args.count, let v = Int(args[i]), v > 0 { cfg.jobs = v }
        case "-h", "--help":
            print("""
            Usage: vision-ocr [options] <image_or_pdf_or_dir>...
              --fast            Use fast recognition level (default: accurate)
              --json            Output JSONL per page with normalized top-left bounding boxes
              --grep <regex>    Case-insensitive regex filter; only output matching pages
              --crop <dir>      With --grep, save padded JPEG crops around matching blocks
              --pad <float>     Normalized padding around crops (default: 0.04)
              --dpi <float>     PDF render DPI (default: 200)
              --max-dim <px>    Max image side for Vision pass (default: 3200; 0=original)
              --jobs, -j <N>    Parallel workers (default: 4)
            """)
            exit(0)
        default:
            cfg.inputs.append(a)
        }
        i += 1
    }
    return cfg
}

let supportedExts: Set<String> = ["jpg", "jpeg", "png", "tif", "tiff", "webp", "heic", "bmp", "gif", "pdf"]

func collectFiles(_ inputs: [String]) -> [String] {
    let fm = FileManager.default
    var out: [String] = []
    for raw in inputs {
        let path = (raw as NSString).expandingTildeInPath
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: path, isDirectory: &isDir) else {
            fputs("vision-ocr: path not found: \(raw)\n", stderr)
            continue
        }
        if isDir.boolValue {
            if let enumerator = fm.enumerator(atPath: path) {
                var sub: [String] = []
                for case let rel as String in enumerator {
                    let ext = (rel as NSString).pathExtension.lowercased()
                    if supportedExts.contains(ext) {
                        sub.append((path as NSString).appendingPathComponent(rel))
                    }
                }
                out.append(contentsOf: sub.sorted())
            }
        } else {
            out.append(path)
        }
    }
    return out
}

func resizeIfNeeded(_ img: CGImage, maxDim: Int) -> CGImage {
    guard maxDim > 0 else { return img }
    let longest = max(img.width, img.height)
    guard longest > maxDim else { return img }
    let scale = Double(maxDim) / Double(longest)
    let nw = max(1, Int(Double(img.width) * scale))
    let nh = max(1, Int(Double(img.height) * scale))
    let cs = CGColorSpaceCreateDeviceRGB()
    guard let ctx = CGContext(
        data: nil, width: nw, height: nh, bitsPerComponent: 8, bytesPerRow: 0,
        space: cs, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    ) else { return img }
    ctx.interpolationQuality = .high
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: nw, height: nh))
    return ctx.makeImage() ?? img
}

func loadCGImages(from path: String, dpi: CGFloat, maxDim: Int) -> [(Int, CGImage)] {
    let url = URL(fileURLWithPath: path)
    let ext = url.pathExtension.lowercased()
    if ext == "pdf" {
        guard let doc = CGPDFDocument(url as CFURL) else { return [] }
        var pages: [(Int, CGImage)] = []
        let scale = dpi / 72.0
        for idx in 1...max(1, doc.numberOfPages) {
            guard let page = doc.page(at: idx) else { continue }
            let box = page.getBoxRect(.mediaBox)
            let w = max(1, Int(box.width * scale))
            let h = max(1, Int(box.height * scale))
            let cs = CGColorSpaceCreateDeviceRGB()
            guard let ctx = CGContext(
                data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                space: cs, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ) else { continue }
            ctx.setFillColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 1.0)
            ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
            ctx.scaleBy(x: scale, y: scale)
            ctx.translateBy(x: -box.origin.x, y: -box.origin.y)
            ctx.drawPDFPage(page)
            if let img = ctx.makeImage() {
                pages.append((idx, resizeIfNeeded(img, maxDim: maxDim)))
            }
        }
        return pages
    } else {
        guard let src = CGImageSourceCreateWithURL(url as CFURL, nil) else { return [] }
        if maxDim > 0 {
            let opts: [CFString: Any] = [
                kCGImageSourceCreateThumbnailFromImageAlways: true,
                kCGImageSourceCreateThumbnailWithTransform: true,
                kCGImageSourceThumbnailMaxPixelSize: maxDim
            ]
            if let thumb = CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary) {
                return [(1, thumb)]
            }
        }
        guard let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return [] }
        return [(1, img)]
    }
}

func saveCrop(image: CGImage, box: Box, pad: Double, outPath: String) -> Bool {
    let w = Double(image.width)
    let h = Double(image.height)
    let x0 = max(0.0, (box.x - pad) * w)
    let y0 = max(0.0, (box.y - pad) * h)
    let x1 = min(w, (box.x + box.w + pad) * w)
    let y1 = min(h, (box.y + box.h + pad) * h)
    let rect = CGRect(x: x0, y: y0, width: max(1.0, x1 - x0), height: max(1.0, y1 - y0))
    guard let cropped = image.cropping(to: rect) else { return false }
    let outURL = URL(fileURLWithPath: outPath)
    guard let dest = CGImageDestinationCreateWithURL(outURL as CFURL, UTType.jpeg.identifier as CFString, 1, nil) else {
        return false
    }
    let opts: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: 0.90]
    CGImageDestinationAddImage(dest, cropped, opts as CFDictionary)
    return CGImageDestinationFinalize(dest)
}

func recognize(image: CGImage, file: String, page: Int, cfg: Config, regex: NSRegularExpression?) -> PageResult {
    let t0 = DispatchTime.now()
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = cfg.fast ? .fast : .accurate
    request.usesLanguageCorrection = true
    let handler = VNImageRequestHandler(cgImage: image, options: [:])
    var boxes: [Box] = []
    do {
        try handler.perform([request])
        if let obs = request.results {
            for item in obs {
                guard let cand = item.topCandidates(1).first else { continue }
                let bb = item.boundingBox
                // Vision uses bottom-left origin; convert to top-left normalized
                let topY = 1.0 - bb.origin.y - bb.size.height
                boxes.append(Box(
                    text: cand.string,
                    confidence: cand.confidence,
                    x: Double(bb.origin.x),
                    y: Double(topY),
                    w: Double(bb.size.width),
                    h: Double(bb.size.height)
                ))
            }
        }
    } catch {
        fputs("vision-ocr: error on \(file) p\(page): \(error)\n", stderr)
    }

    // Sort top-to-bottom, left-to-right (roughly)
    boxes.sort { a, b in
        if abs(a.y - b.y) > 0.012 { return a.y < b.y }
        return a.x < b.x
    }

    let elapsed = Int((DispatchTime.now().uptimeNanoseconds - t0.uptimeNanoseconds) / 1_000_000)
    let fullText = boxes.map { $0.text }.joined(separator: "\n")

    var matchedBoxes: [Box]? = nil
    var savedCrops: [String]? = nil
    if let rx = regex {
        let hits = boxes.filter { b in
            let range = NSRange(location: 0, length: b.text.utf16.count)
            return rx.firstMatch(in: b.text, options: [], range: range) != nil
        }
        matchedBoxes = hits
        if !hits.isEmpty, let cdir = cfg.cropDir {
            let base = ((file as NSString).lastPathComponent as NSString).deletingPathExtension
            var paths: [String] = []
            // Merge overlapping/close hit regions or crop each hit with wider horizontal strip
            for (idx, hit) in hits.enumerated() {
                // Expand horizontally slightly more for ledger/table rows
                let rowBox = Box(
                    text: hit.text,
                    confidence: hit.confidence,
                    x: max(0.0, hit.x - 0.10),
                    y: hit.y,
                    w: min(1.0, hit.w + 0.25),
                    h: hit.h
                )
                let fname = "\(base)_p\(page)_hit\(idx + 1).jpg"
                let outPath = (cdir as NSString).appendingPathComponent(fname)
                if saveCrop(image: image, box: rowBox, pad: cfg.cropPad, outPath: outPath) {
                    paths.append(outPath)
                }
            }
            savedCrops = paths
        }
    }

    return PageResult(
        file: file,
        page: page,
        width: image.width,
        height: image.height,
        elapsed_ms: elapsed,
        text: fullText,
        blocks: boxes,
        matches: matchedBoxes,
        crops: savedCrops
    )
}

let cfg = parseArgs()
if cfg.inputs.isEmpty {
    fputs("vision-ocr: no input files provided (use --help)\n", stderr)
    exit(1)
}

var regex: NSRegularExpression? = nil
if let pat = cfg.grepPattern {
    do {
        regex = try NSRegularExpression(pattern: pat, options: [.caseInsensitive])
    } catch {
        fputs("vision-ocr: invalid regex '\(pat)': \(error)\n", stderr)
        exit(2)
    }
}

if let cdir = cfg.cropDir {
    try? FileManager.default.createDirectory(atPath: cdir, withIntermediateDirectories: true)
}

let files = collectFiles(cfg.inputs)
let sem = DispatchSemaphore(value: cfg.jobs)
let group = DispatchGroup()
let lock = NSLock()
var allResults: [(Int, PageResult)] = []

for (fileIdx, file) in files.enumerated() {
    sem.wait()
    group.enter()
    DispatchQueue.global(qos: .userInitiated).async {
        defer {
            sem.signal()
            group.leave()
        }
        let pages = loadCGImages(from: file, dpi: cfg.pdfDpi, maxDim: cfg.maxDim)
        for (pageNum, img) in pages {
            let res = recognize(image: img, file: file, page: pageNum, cfg: cfg, regex: regex)
            lock.lock()
            allResults.append((fileIdx * 10000 + pageNum, res))
            lock.unlock()
        }
    }
}
group.wait()

allResults.sort { $0.0 < $1.0 }
let encoder = JSONEncoder()
encoder.outputFormatting = [.withoutEscapingSlashes]

for (_, res) in allResults {
    if regex != nil && (res.matches?.isEmpty ?? true) {
        continue
    }
    if cfg.jsonOutput {
        if let data = try? encoder.encode(res), let s = String(data: data, encoding: .utf8) {
            print(s)
        }
    } else {
        print("=== \(res.file) [page \(res.page), \(res.width)x\(res.height), \(res.elapsed_ms)ms] ===")
        if let matches = res.matches {
            for m in matches {
                print(String(format: "  [match conf=%.2f x=%.3f y=%.3f] %@", m.confidence, m.x, m.y, m.text))
            }
            if let crops = res.crops, !crops.isEmpty {
                for c in crops {
                    print("  [crop] \(c)")
                }
            }
        } else {
            print(res.text)
        }
    }
}
