import SwiftUI
import PhotosUI
import AVFoundation
import Speech
import Vision
import UniformTypeIdentifiers
import CoreTransferable
import WebKit

// 菜谱收集：做菜视频 / 家人口述 / 手写菜谱 → 管家整理成一份能照着做的菜谱。
// 视频在手机上处理：截关键帧、识别画面字幕（Vision）、转写配音（Speech），服务器只收文字和几张小图。

// MARK: - 选视频

struct PickedMovie: Transferable, Identifiable {
    let url: URL
    var id: String { url.path }
    static var transferRepresentation: some TransferRepresentation {
        FileRepresentation(contentType: .movie) { SentTransferredFile($0.url) } importing: { received in
            let dst = FileManager.default.temporaryDirectory.appendingPathComponent("recipe-" + UUID().uuidString)
                .appendingPathExtension(received.file.pathExtension.isEmpty ? "mov" : received.file.pathExtension)
            try? FileManager.default.removeItem(at: dst)
            try FileManager.default.copyItem(at: received.file, to: dst)
            return PickedMovie(url: dst)
        }
    }
}

// MARK: - 视频处理

private final class Once: @unchecked Sendable { var done = false }

@MainActor
final class VideoDigester: ObservableObject {
    @Published var stage = "读取视频"
    @Published var progress: Double = 0
    @Published var thumbs: [UIImage] = []
    @Published var heard: [String] = []      // 听到的配音（带时间）
    @Published var captions: [String] = []   // 画面上的字幕
    @Published var error: String?
    @Published var done = false

    var duration: Double = 0
    var keyframes: [(UIImage, Double)] = []

    func run(url: URL) async {
        let asset = AVURLAsset(url: url)
        do {
            duration = try await asset.load(.duration).seconds
            guard duration.isFinite, duration > 1 else { error = "读不出这个视频"; return }
            if duration > 15 * 60 { error = "视频太长了（超过 15 分钟），剪一段做菜的部分再试"; return }

            // 1. 截画面 + 识别字幕
            stage = "截取画面、识别字幕"
            let n = min(24, max(8, Int(duration / 4)))
            let gen = AVAssetImageGenerator(asset: asset)
            gen.appliesPreferredTrackTransform = true
            gen.maximumSize = CGSize(width: 640, height: 640)
            gen.requestedTimeToleranceBefore = CMTime(seconds: 0.4, preferredTimescale: 600)
            gen.requestedTimeToleranceAfter = CMTime(seconds: 0.4, preferredTimescale: 600)
            var all: [(UIImage, Double)] = []
            var lastCaption = ""
            for k in 0..<n {
                let t = duration * (0.03 + 0.94 * Double(k) / Double(max(n - 1, 1)))
                guard let shot = try? await gen.image(at: CMTime(seconds: t, preferredTimescale: 600)) else { continue }
                let cg = shot.image
                let img = UIImage(cgImage: cg)
                all.append((img, t))
                thumbs.append(img)
                let text = await Self.ocr(cg)
                if !text.isEmpty, !Self.similar(text, lastCaption) {
                    captions.append("[\(Self.mmss(t))] " + text)
                    lastCaption = text
                }
                progress = 0.5 * Double(k + 1) / Double(n)
            }
            guard !all.isEmpty else { error = "截不出画面，换一个视频试试"; return }
            // 均匀挑 8 张关键帧给管家（最后一张通常是成品）
            let m = min(8, all.count)
            keyframes = (0..<m).map { all[Int((Double($0) * Double(all.count - 1) / Double(max(m - 1, 1))).rounded())] }

            // 2. 转写配音
            stage = "听配音"
            let audioTracks = try await asset.loadTracks(withMediaType: .audio)
            if !audioTracks.isEmpty, await Self.speechAuth() {
                let audio = FileManager.default.temporaryDirectory.appendingPathComponent("recipe-audio-" + UUID().uuidString + ".m4a")
                if await Self.exportAudio(asset, to: audio) {
                    let lines = await Self.transcribe(audio) { [weak self] partial in
                        Task { @MainActor in self?.heard = partial }
                    }
                    heard = lines
                    try? FileManager.default.removeItem(at: audio)
                }
            }
            progress = 1
            stage = heard.isEmpty && captions.isEmpty ? "没听到配音、也没认出字幕，管家会只看画面" : "处理好了"
            done = true
        } catch {
            self.error = "读视频失败：\(error.localizedDescription)"
        }
    }

    nonisolated static func mmss(_ t: Double) -> String { String(format: "%02d:%02d", Int(t) / 60, Int(t) % 60) }

    private static func similar(_ a: String, _ b: String) -> Bool {
        if a == b { return true }
        let sa = Set(a), sb = Set(b)
        guard !sa.isEmpty, !sb.isEmpty else { return false }
        return Double(sa.intersection(sb).count) / Double(max(sa.count, sb.count)) > 0.8
    }

    nonisolated private static func ocr(_ cg: CGImage) async -> String {
        let req = VNRecognizeTextRequest()
        req.recognitionLevel = .accurate
        req.recognitionLanguages = ["zh-Hans", "en-US"]
        req.usesLanguageCorrection = true
        guard (try? VNImageRequestHandler(cgImage: cg).perform([req])) != nil else { return "" }
        let lines = (req.results ?? []).compactMap { o -> String? in
            guard let t = o.topCandidates(1).first, t.confidence > 0.5 else { return nil }
            let s = t.string.trimmingCharacters(in: .whitespaces)
            return s.count >= 2 ? s : nil
        }
        return lines.prefix(6).joined(separator: " / ")
    }

    nonisolated private static func speechAuth() async -> Bool {
        await withCheckedContinuation { (c: CheckedContinuation<Bool, Never>) in
            SFSpeechRecognizer.requestAuthorization { c.resume(returning: $0 == .authorized) }
        }
    }

    nonisolated private static func exportAudio(_ asset: AVAsset, to url: URL) async -> Bool {
        guard let exp = AVAssetExportSession(asset: asset, presetName: AVAssetExportPresetAppleM4A) else { return false }
        exp.outputURL = url
        exp.outputFileType = .m4a
        await exp.export()
        return exp.status == .completed
    }

    /// 配音 → 带时间的句子（大约每 6 秒或一个停顿一行）
    nonisolated private static func transcribe(_ url: URL, partial: @escaping ([String]) -> Void) async -> [String] {
        guard let rec = SFSpeechRecognizer(locale: Locale(identifier: "zh-CN")), rec.isAvailable else { return [] }
        let req = SFSpeechURLRecognitionRequest(url: url)
        req.shouldReportPartialResults = true
        req.addsPunctuation = true
        if rec.supportsOnDeviceRecognition { req.requiresOnDeviceRecognition = true }   // 本地识别没有一分钟的限制
        let once = Once()
        return await withCheckedContinuation { (c: CheckedContinuation<[String], Never>) in
            _ = rec.recognitionTask(with: req) { r, e in
                if once.done { return }
                if let r {
                    let ls = VideoDigester.lines(r.bestTranscription)
                    if r.isFinal { once.done = true; c.resume(returning: ls) } else { partial(ls) }
                } else if e != nil {
                    once.done = true
                    c.resume(returning: [])
                }
            }
        }
    }

    nonisolated static func lines(_ tr: SFTranscription) -> [String] {
        var out: [String] = []
        var cur = "", start = -1.0, last = 0.0
        for s in tr.segments {
            if start < 0 { start = s.timestamp }
            if !cur.isEmpty && (s.timestamp - start > 6 || s.timestamp - last > 1.2) {
                out.append("[\(mmss(start))] " + cur)
                cur = ""; start = s.timestamp
            }
            cur += s.substring
            last = s.timestamp + s.duration
        }
        if !cur.isEmpty { out.append("[\(mmss(max(start, 0)))] " + cur) }
        return out
    }
}

/// 处理视频的过程：画面一帧帧铺出来、听到的话一行行冒出来，好了自动交给管家
struct VideoImportView: View {
    @EnvironmentObject var butler: Butler
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss
    let url: URL
    var caption = ""        // 链接导入时：视频文案
    var source = ""         // 「抖音 @某某」
    @StateObject private var dg = VideoDigester()
    @State private var note = ""

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text(dg.stage).font(.system(size: 15, weight: .semibold)).foregroundStyle(Color.ink)
                            Spacer()
                            if !dg.done && dg.error == nil { ProgressView() }
                        }
                        ProgressBar(value: dg.progress, color: .brand, height: 5)
                    }
                    if let e = dg.error {
                        Label(e, systemImage: "exclamationmark.triangle").font(.system(size: 13)).foregroundStyle(Color.tomato)
                    }
                    if !dg.thumbs.isEmpty {
                        LazyVGrid(columns: Array(repeating: GridItem(.flexible(), spacing: 4), count: 4), spacing: 4) {
                            ForEach(Array(dg.thumbs.enumerated()), id: \.offset) { _, img in
                                Image(uiImage: img).resizable().scaledToFill()
                                    .frame(minWidth: 0, maxWidth: .infinity).frame(height: 96).clipped()
                                    .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                                    .transition(.scale(scale: 0.6).combined(with: .opacity))
                            }
                        }
                        .animation(.spring(duration: 0.35), value: dg.thumbs.count)
                    }
                    if !caption.isEmpty { TranscriptBox(title: "视频文案", icon: "text.quote", lines: [caption]) }
                    if !dg.captions.isEmpty { TranscriptBox(title: "画面字幕 \(dg.captions.count) 条", icon: "captions.bubble", lines: dg.captions) }
                    if !dg.heard.isEmpty { TranscriptBox(title: "听到的配音", icon: "waveform", lines: dg.heard) }
                    if dg.done {
                        TextField("补充一句（可不填），比如「我只有空气炸锅」", text: $note, axis: .vertical)
                            .font(.system(size: 15)).padding(12).surface()
                        Button {
                            let t = "把这个视频做成菜谱" + (source.isEmpty ? "" : "（\(source)）") + (note.isEmpty ? "" : "。" + note)
                            butler.sendVideo(t, frames: dg.keyframes, duration: dg.duration, transcript: dg.heard.joined(separator: "\n"),
                                             ocr: dg.captions, caption: caption, source: source, store: store)
                            dismiss()
                        } label: { Label("交给管家整理", systemImage: "sparkles") }
                        .buttonStyle(PrimaryButton())
                    }
                    Text("视频只在手机上处理，发给管家的是 8 张小截图和文字。").font(.system(size: 11)).foregroundStyle(Color.ink3)
                }
                .padding(16)
            }
            .background(PageBackground())
            .navigationTitle("视频变菜谱").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } } }
        }
        .task { await dg.run(url: url) }
    }
}

private struct TranscriptBox: View {
    let title: String
    let icon: String
    let lines: [String]
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Label(title, systemImage: icon).font(.system(size: 12.5, weight: .semibold)).foregroundStyle(Color.ink2)
            ForEach(Array(lines.suffix(8).enumerated()), id: \.offset) { _, l in
                Text(l).font(.system(size: 12.5)).foregroundStyle(Color.ink).lineLimit(4)
            }
            if lines.count > 8 { Text("…共 \(lines.count) 行").font(.system(size: 11)).foregroundStyle(Color.ink3) }
        }
        .padding(12).frame(maxWidth: .infinity, alignment: .leading).surface()
    }
}

/// 用户消息里的视频：一条胶片
struct VideoStrip: View {
    @EnvironmentObject var butler: Butler
    let message: ChatMessage
    var body: some View {
        VStack(alignment: .trailing, spacing: 4) {
            HStack(spacing: 2) {
                ForEach(message.images.prefix(6), id: \.self) { name in
                    if let img = butler.image(name) {
                        Image(uiImage: img).resizable().scaledToFill().frame(width: 34, height: 54).clipped()
                    }
                }
            }
            .padding(4).background(Color.ink).clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
            .overlay(Image(systemName: "play.circle.fill").font(.system(size: 24)).foregroundStyle(.white.opacity(0.9)))
            let v = message.video ?? .null
            Text("🎬 \(VideoDigester.mmss(v["duration"].num)) · 字幕 \(v["ocr"].arr.count) 条 · 配音 \(v["transcript"].str.isEmpty ? "无" : "已转写")")
                .font(.system(size: 11)).foregroundStyle(Color.ink3)
        }
    }
}

// MARK: - 粘贴链接导入

/// 抖音 / 小红书 / B 站的分享文字里有没有链接
func recipeLinkIn(_ text: String) -> Bool {
    text.range(of: #"https?://[^\s]*(douyin\.com|xiaohongshu\.com|xhslink\.(com|cn)|rednote\.com|bilibili\.com|b23\.tv)"#, options: .regularExpression) != nil
}

/// 粘贴分享链接：服务器解析 → 手机下载视频 → 走和相册视频一样的本地处理；图文笔记直接把图交给管家
struct LinkImportView: View {
    @EnvironmentObject var butler: Butler
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss
    let text: String
    @State private var stage = "解析链接"
    @State private var info: JSONValue?
    @State private var cover: UIImage?
    @State private var file: URL?
    @State private var error: String?

    var body: some View {
        if let file, let info {
            VideoImportView(url: file, caption: info["text"].str,
                            source: info["platform"].str + (info["author"].str.isEmpty ? "" : " @" + info["author"].str))
        } else {
            NavigationStack {
                VStack(alignment: .leading, spacing: 16) {
                    if let info {
                        HStack(alignment: .top, spacing: 12) {
                            if let cover {
                                Image(uiImage: cover).resizable().scaledToFill().frame(width: 84, height: 112).clipped()
                                    .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                            }
                            VStack(alignment: .leading, spacing: 6) {
                                Text(info["platform"].str + (info["author"].str.isEmpty ? "" : " · @" + info["author"].str))
                                    .font(.system(size: 12, weight: .semibold)).foregroundStyle(Color.brand)
                                Text(info["title"].str.isEmpty ? info["text"].str : info["title"].str)
                                    .font(.system(size: 15, weight: .semibold)).foregroundStyle(Color.ink).lineLimit(3)
                                if !info["title"].str.isEmpty {
                                    Text(info["text"].str).font(.system(size: 12.5)).foregroundStyle(Color.ink2).lineLimit(4)
                                }
                            }
                        }
                        .padding(12).surface()
                    }
                    if let error {
                        Label(error, systemImage: "exclamationmark.triangle").font(.system(size: 14)).foregroundStyle(Color.tomato)
                        Text("也可以在抖音 / 小红书里「保存到相册」，再用「视频变菜谱」从相册选。").font(.system(size: 12.5)).foregroundStyle(Color.ink2)
                    } else {
                        HStack(spacing: 10) { ProgressView(); Text(stage).font(.system(size: 15)).foregroundStyle(Color.ink2) }
                    }
                    Spacer()
                }
                .padding(16)
                .background(PageBackground())
                .navigationTitle("链接变菜谱").navigationBarTitleDisplayMode(.inline)
                .toolbar { ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } } }
            }
            .task { await run() }
        }
    }

    private func download(_ s: String, headers: JSONValue, ext: String) async throws -> URL {
        guard let u = URL(string: s) else { throw URLError(.badURL) }
        var req = URLRequest(url: u, timeoutInterval: 90)
        for (k, v) in headers.obj { req.setValue(v.str, forHTTPHeaderField: k) }
        let (tmp, resp) = try await URLSession.shared.download(for: req)
        if let h = resp as? HTTPURLResponse, h.statusCode >= 400 { throw URLError(.badServerResponse) }
        let dst = FileManager.default.temporaryDirectory.appendingPathComponent("link-" + UUID().uuidString).appendingPathExtension(ext)
        try FileManager.default.moveItem(at: tmp, to: dst)
        return dst
    }

    private func run() async {
        // 抖音只能在手机上打开分享页拿（服务器在海外，抖音不给数据）；小红书、B 站先走服务器，不行再在手机上打开
        let douyin = text.contains("douyin.com")
        var v: JSONValue?
        var firstError: Error?
        if !douyin {
            do { v = try await butler.resolveLink(text) } catch { firstError = error }
        }
        if v == nil, !text.contains("b23.tv"), !text.contains("bilibili.com"), let page = firstLink(text) {
            stage = "在手机上打开分享页…"
            v = await WebVideoGrabber.grab(page)
        }
        guard let v else {
            error = firstError.map { ($0 as NSError).domain == "link" ? $0.localizedDescription : "解析失败：\($0.localizedDescription)" }
                ?? "这个链接里没找到视频（可能需要登录，或是图文笔记）"
            return
        }
        info = v
        do {
            if let c = URL(string: v["cover"].str), let r = try? await URLSession.shared.data(from: c) { cover = UIImage(data: r.0) }
            if !v["video"].str.isEmpty {
                stage = "下载视频…"
                file = try await download(v["video"].str, headers: v["headers"], ext: "mp4")
            } else {
                stage = "下载图片…"
                var imgs: [UIImage] = []
                for s in v["images"].strs.prefix(6) {
                    if let f = try? await download(s, headers: v["headers"], ext: "jpg"), let d = try? Data(contentsOf: f), let i = UIImage(data: d) { imgs.append(i) }
                }
                guard !imgs.isEmpty else { throw URLError(.cannotDecodeContentData) }
                let t = "把这篇\(v["platform"].str)笔记整理成菜谱" + (v["title"].str.isEmpty ? "" : "「\(v["title"].str)」") + "。笔记文案：" + v["text"].str
                butler.sendImages(t, images: imgs, store: store)
                dismiss()
            }
        } catch {
            self.error = "下载失败：\(error.localizedDescription)。可以在 App 里「保存到相册」后用「相册视频变菜谱」"
        }
    }

    private func firstLink(_ t: String) -> URL? {
        guard let r = t.range(of: #"https?://[^\s，。！？、]+"#, options: .regularExpression) else { return nil }
        return URL(string: String(t[r]))
    }
}

/// 在手机上用一个看不见的网页打开分享页（和用户自己用 Safari 打开一样），等视频开始加载后取出视频地址和文案
@MainActor
final class WebVideoGrabber: NSObject, WKNavigationDelegate {
    private static var live: WebVideoGrabber?
    private let web: WKWebView
    private var cont: CheckedContinuation<JSONValue?, Never>?
    private var page: URL

    private init(_ url: URL) {
        page = url
        let cfg = WKWebViewConfiguration()
        cfg.allowsInlineMediaPlayback = true
        cfg.mediaTypesRequiringUserActionForPlayback = []
        cfg.websiteDataStore = .nonPersistent()
        web = WKWebView(frame: CGRect(x: 0, y: 0, width: 390, height: 844), configuration: cfg)
        web.customUserAgent = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
        super.init()
        web.navigationDelegate = self
    }

    static func grab(_ url: URL) async -> JSONValue? {
        let g = WebVideoGrabber(url)
        live = g
        // 放进窗口（不可见）里，视频才会真的加载
        if let win = UIApplication.shared.connectedScenes.compactMap({ ($0 as? UIWindowScene)?.keyWindow }).first {
            g.web.alpha = 0.01
            g.web.isUserInteractionEnabled = false
            win.addSubview(g.web)
        }
        defer { g.web.removeFromSuperview(); live = nil }
        return await withCheckedContinuation { c in
            g.cont = c
            g.web.load(URLRequest(url: url))
            Task { @MainActor in await g.poll() }
        }
    }

    private static let js = #"""
    (() => {
      const https = u => (u || '').replace(/^\/\//, 'https://').replace(/^http:\/\//, 'https://');
      const find = (o, k, d = 0) => { if (!o || typeof o !== 'object' || d > 12) return null; if (k in o) return o[k];
        for (const v of Object.values(o)) { const r = find(v, k, d + 1); if (r) return r; } return null; };
      let video = '', title = '', desc = '', author = '', imgs = [];
      try {   // 小红书：页面里的笔记数据
        const m = window.__INITIAL_STATE__ && window.__INITIAL_STATE__.note && window.__INITIAL_STATE__.note.noteDetailMap;
        const n = m && Object.values(m).map(x => x && x.note).find(x => x && x.title !== undefined);
        if (n) {
          const s = (n.video && n.video.media && n.video.media.stream) || {};
          const h = (s.h264 || [])[0] || (s.h265 || [])[0];
          video = h ? (h.masterUrl || (h.backupUrls || [])[0] || '') : '';
          title = n.title || ''; desc = n.desc || ''; author = (n.user || {}).nickname || '';
          imgs = (n.imageList || []).map(i => i.urlDefault || i.url).filter(Boolean);
        }
      } catch (e) {}
      try {   // 抖音：分享页里的视频数据
        const it = (find(window._ROUTER_DATA, 'item_list') || [])[0];
        if (it && !video) {
          video = ((((it.video || {}).play_addr || {}).url_list) || [])[0] || '';
          desc = it.desc || desc; author = (it.author || {}).nickname || author;
        }
      } catch (e) {}
      const vids = [...document.querySelectorAll('video')].map(v => v.currentSrc || v.src || (v.querySelector('source')||{}).src || '')
        .filter(s => s.startsWith('http'));
      if (!video && vids.length) video = vids[0];
      const v0 = document.querySelector('video'); if (v0) { try { v0.muted = true; v0.play(); } catch (e) {} }
      const meta = n => (document.querySelector(`meta[property="${n}"],meta[name="${n}"]`) || {}).content || '';
      if (!imgs.length) imgs = [...document.querySelectorAll('img')].filter(i => i.naturalWidth >= 400).map(i => i.currentSrc || i.src).filter(s => s.startsWith('http'));
      return JSON.stringify({video: https(video), title: title || meta('og:title') || document.title || '', desc: desc || meta('description') || meta('og:description') || '',
        author, cover: https(imgs[0] || meta('og:image') || ''), images: imgs.slice(0, 9).map(https), host: location.host,
        body: (document.body ? document.body.innerText : '').slice(0, 1200)});
    })()
    """#

    private func poll() async {
        var last: [String: JSONValue] = [:]
        for k in 0..<36 {          // 最多等 18 秒
            try? await Task.sleep(nanoseconds: 500_000_000)
            guard cont != nil else { return }
            if let s = try? await web.evaluateJavaScript(Self.js) as? String, let d = s.data(using: .utf8),
               let v = try? JSONDecoder().decode(JSONValue.self, from: d) {
                last = v.obj
                if !v["video"].str.isEmpty { break }
                if k > 16, !v["images"].arr.isEmpty, v["host"].str.contains("xiaohongshu") { break }   // 小红书图文笔记
            }
        }
        finish(last)
    }

    private func finish(_ o: [String: JSONValue]) {
        guard let c = cont else { return }
        cont = nil
        let video = o["video"]?.str ?? ""
        let images = video.isEmpty ? (o["images"]?.strs ?? []) : []
        guard !video.isEmpty || !images.isEmpty else { c.resume(returning: nil); return }
        let host = o["host"]?.str ?? ""
        let platform = host.contains("douyin") ? "抖音" : host.contains("xiaohongshu") ? "小红书" : host.contains("bilibili") ? "B站" : "网页"
        var desc = o["desc"]?.str ?? ""
        if desc.count < 8 { desc = o["body"]?.str ?? desc }
        let title = (o["title"]?.str ?? "").replacingOccurrences(of: " - 抖音", with: "").replacingOccurrences(of: " - 小红书", with: "")
        c.resume(returning: .object([
            "platform": .string(platform), "title": .string(title), "text": .string(String(desc.prefix(1500))), "author": .string(o["author"]?.str ?? ""),
            "video": .string(video), "images": .array(images.map { .string($0) }), "cover": .string(o["cover"]?.str ?? ""),
            "headers": .object(["User-Agent": .string(web.customUserAgent ?? ""), "Referer": .string((web.url ?? page).absoluteString)]),
        ]))
    }
}

// MARK: - 菜谱卡片

private let pantryWords = ["盐", "油", "生抽", "老抽", "酱油", "醋", "糖", "料酒", "水", "淀粉", "胡椒", "味精", "鸡精", "葱", "姜", "蒜", "香油", "蚝油", "八角", "花椒", "冰糖"]

struct RecipeDocCard: View {
    @EnvironmentObject var butler: Butler
    let card: JSONValue
    var message: ChatMessage? = nil
    var full = false
    @State private var healthy = false
    @State private var expanded = false
    @State private var cooking = false

    private var latest: Bool {
        guard let message else { return true }
        let id = card["id"].str
        let last = butler.messages.last { m in m.segments.contains { $0.card?["id"].str == id } }
        return last?.id == message.id
    }

    var body: some View {
        if !latest {
            HStack(spacing: 8) {
                Image(systemName: "doc.text").foregroundStyle(Color.ink3)
                Text("「\(card["title"].str)」第 \(max(card["version"].int, 1)) 版 · 已更新").font(.system(size: 12.5)).foregroundStyle(Color.ink3)
            }
            .padding(10).frame(maxWidth: .infinity, alignment: .leading).background(Color.fill)
            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        } else {
            VStack(alignment: .leading, spacing: 0) {
                RecipeCover(card: card)
                VStack(alignment: .leading, spacing: 14) {
                    ClarityBar(card: card)
                    if !card["healthy"]["changes"].arr.isEmpty {
                        Picker("", selection: $healthy) {
                            Text("原版").tag(false)
                            Text("健康版 −\(max(card["healthy"]["kcal_before"].int - card["healthy"]["kcal_after"].int, 0)) kcal").tag(true)
                        }
                        .pickerStyle(.segmented)
                        if healthy { HealthyDiff(h: card["healthy"]) }
                    }
                    IngredientCloud(card: card)
                    StepList(card: card, expanded: full || expanded)
                    if !full && card["steps"].arr.count > 3 {
                        Button(expanded ? "收起" : "展开全部 \(card["steps"].arr.count) 步") { withAnimation(.easeOut(duration: 0.2)) { expanded.toggle() } }
                            .font(.system(size: 13, weight: .semibold)).foregroundStyle(Color.brand)
                    }
                    ForEach(card["tips"].strs, id: \.self) { t in
                        Text("💡 " + t).font(.system(size: 12.5)).foregroundStyle(Color.ink2)
                    }
                    actions
                }
                .padding(16)
            }
            .surface()
            .fullScreenCover(isPresented: $cooking) { CookingView(recipe: cookJSON) }
        }
    }

    private var need: [String] {
        let fridge = butler.fridge
        return card["ingredients"].arr.map { $0["name"].str }.filter { n in
            !n.isEmpty && !pantryWords.contains(where: { n == $0 || n.hasSuffix($0) && n.count <= $0.count + 1 })
                && !fridge.contains(where: { $0.contains(n) || n.contains($0) })
        }
    }

    private var cookJSON: JSONValue {
        let ings = card["ingredients"].arr.map { JSONValue.string($0["name"].str + " " + $0["amount"].str) }
        let steps = card["steps"].arr.map { JSONValue.string($0["text"].str) }
        let imgs = card["steps"].arr.map { JSONValue.string($0["frame"].str) }
        return .object(["title": card["title"], "amounts": .array(ings), "steps": .array(steps), "step_images": .array(imgs),
                        "need": .array(need.map { .string($0) }), "have": .array([])])
    }

    private var actions: some View {
        let saved = butler.inBook(card["id"].str)
        return VStack(spacing: 8) {
            HStack(spacing: 8) {
                Button { cooking = true; butler.cooked(card["title"].str, tags: card["tags"].strs) } label: { Label("开始做", systemImage: "frying.pan") }
                    .buttonStyle(PrimaryButton())
                Button {
                    UIImpactFeedbackGenerator(style: .light).impactOccurred()
                    if saved { butler.removeFromBook(card["id"].str) } else { butler.saveToBook(card) }
                } label: { Label(saved ? "已在菜谱本" : "存进菜谱本", systemImage: saved ? "checkmark.circle.fill" : "book") }
                    .buttonStyle(SoftButton(color: saved ? .brand : .ink))
            }
            if !need.isEmpty { BuyButton(items: need) }
        }
    }
}

private struct RecipeCover: View {
    @EnvironmentObject var butler: Butler
    let card: JSONValue
    private var badge: String {
        let origin = card["origin"].str
        if !origin.isEmpty { return (card["source"].str == "video" ? "🎬 " : "📕 ") + origin }
        switch card["source"].str {
        case "voice": return "👵 " + (card["author"].str.isEmpty ? "家传" : card["author"].str) + "的菜谱"
        case "photo": return "📝 手写菜谱整理"
        default: return "🎬 视频整理"
        }
    }
    var body: some View {
        ZStack(alignment: .bottomLeading) {
            if let name = card["cover"].str.isEmpty ? nil : card["cover"].str, let img = butler.image(name) {
                Image(uiImage: img).resizable().scaledToFill().frame(height: 190).frame(maxWidth: .infinity).clipped()
                LinearGradient(colors: [.clear, .black.opacity(0.65)], startPoint: .center, endPoint: .bottom)
            } else {
                LinearGradient(colors: [Color.butterSoft, Color.brandSoft], startPoint: .topLeading, endPoint: .bottomTrailing).frame(height: 130)
                Text(card["source"].str == "voice" ? "🍲" : "🥘").font(.system(size: 64)).opacity(0.35)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topTrailing).padding(14)
            }
            let onPhoto = !card["cover"].str.isEmpty && butler.image(card["cover"].str) != nil
            VStack(alignment: .leading, spacing: 6) {
                Text(badge).font(.system(size: 11, weight: .semibold)).padding(.horizontal, 8).padding(.vertical, 3)
                    .background(.ultraThinMaterial).clipShape(Capsule())
                Text(card["title"].str).font(.system(size: 24, weight: .bold)).foregroundStyle(onPhoto ? .white : Color.ink)
                HStack(spacing: 10) {
                    Text("\(card["servings"].int) 人份")
                    Text("每份 \(card["kcal_per_serving"].int) kcal")
                    if card["minutes"].int > 0 { Text("约 \(card["minutes"].int) 分钟") }
                }
                .font(.system(size: 12, weight: .medium)).foregroundStyle(onPhoto ? .white.opacity(0.9) : Color.ink2)
            }
            .padding(14)
        }
        .frame(maxWidth: .infinity)
        .clipShape(UnevenRoundedRectangle(topLeadingRadius: 16, topTrailingRadius: 16))
    }
}

/// 「说清楚了几处」：模糊的量问清楚一个，这条就往前走一格
private struct ClarityBar: View {
    let card: JSONValue
    var body: some View {
        let left = card["vague"].arr.count, done = card["resolved"].arr.count
        if left + done > 0 {
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    if left > 0 {
                        Label("还有 \(left) 处说不清", systemImage: "questionmark.circle.fill").foregroundStyle(Color.butter)
                    } else {
                        Label("全部问清楚了", systemImage: "checkmark.seal.fill").foregroundStyle(Color.brand)
                    }
                    Spacer()
                    if done > 0 { Text("已问清 \(done) 处").foregroundStyle(Color.ink3) }
                }
                .font(.system(size: 12.5, weight: .semibold))
                ProgressBar(value: Double(done) / Double(max(left + done, 1)), color: left > 0 ? .butter : .brand, height: 5)
            }
        }
    }
}

private struct IngredientCloud: View {
    let card: JSONValue
    var body: some View {
        let resolved = Set(card["resolved"].strs.map { $0.components(separatedBy: " ").first ?? $0 })
        VStack(alignment: .leading, spacing: 8) {
            Text("用料").font(.system(size: 13, weight: .semibold)).foregroundStyle(Color.ink2)
            FlowLayout(spacing: 6) {
                ForEach(Array(card["ingredients"].arr.enumerated()), id: \.offset) { _, i in
                    let vague = i["vague"].bool
                    let ok = resolved.contains(i["name"].str)
                    HStack(spacing: 4) {
                        if vague { Image(systemName: "questionmark").font(.system(size: 9, weight: .bold)) }
                        if ok { Image(systemName: "checkmark").font(.system(size: 9, weight: .bold)) }
                        Text(i["name"].str).fontWeight(.semibold)
                        Text(i["amount"].str.isEmpty ? "?" : i["amount"].str)
                    }
                    .font(.system(size: 12))
                    .foregroundStyle(vague ? Color.butter : ok ? Color.brand : Color.ink)
                    .padding(.horizontal, 9).padding(.vertical, 5)
                    .background(vague ? Color.butterSoft : ok ? Color.brandSoft : Color.fill)
                    .clipShape(Capsule())
                }
            }
        }
    }
}

private struct StepList: View {
    @EnvironmentObject var butler: Butler
    let card: JSONValue
    let expanded: Bool
    var body: some View {
        let steps = card["steps"].arr
        VStack(alignment: .leading, spacing: 10) {
            Text("做法").font(.system(size: 13, weight: .semibold)).foregroundStyle(Color.ink2)
            ForEach(Array(steps.prefix(expanded ? steps.count : 3).enumerated()), id: \.offset) { k, s in
                HStack(alignment: .top, spacing: 10) {
                    Text("\(k + 1)").font(.system(size: 12, weight: .bold, design: .rounded)).foregroundStyle(.white)
                        .frame(width: 22, height: 22).background(s["vague"].bool ? Color.butter : Color.brand).clipShape(Circle())
                    VStack(alignment: .leading, spacing: 4) {
                        Text(s["text"].str).font(.system(size: 14)).foregroundStyle(Color.ink).fixedSize(horizontal: false, vertical: true)
                            .padding(.horizontal, s["vague"].bool ? 4 : 0)
                            .background(s["vague"].bool ? Color.butterSoft : Color.clear)
                        if s["minutes"].num > 0 {
                            Label("\(s["minutes"].str) 分钟", systemImage: "timer").font(.system(size: 11)).foregroundStyle(Color.ink3)
                        }
                    }
                    Spacer(minLength: 0)
                    if !s["frame"].str.isEmpty, let img = butler.image(s["frame"].str) {
                        Image(uiImage: img).resizable().scaledToFill().frame(width: 62, height: 62).clipped()
                            .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                    }
                }
            }
        }
    }
}

private struct HealthyDiff: View {
    let h: JSONValue
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text("\(h["kcal_before"].int)").strikethrough().foregroundStyle(Color.ink3)
                Image(systemName: "arrow.right").font(.system(size: 11)).foregroundStyle(Color.ink3)
                Text("\(h["kcal_after"].int) kcal / 份").font(.system(size: 18, weight: .bold, design: .rounded)).foregroundStyle(Color.brand)
            }
            ForEach(Array(h["changes"].arr.enumerated()), id: \.offset) { _, c in
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text(c["from"].str).strikethrough().foregroundStyle(Color.tomato)
                        Image(systemName: "arrow.right").font(.system(size: 10))
                        Text(c["to"].str).fontWeight(.semibold).foregroundStyle(Color.brand)
                        Spacer(minLength: 0)
                        Text("−\(c["kcal_saved"].int)").font(.system(size: 12, weight: .semibold, design: .rounded)).foregroundStyle(Color.brand)
                    }
                    .font(.system(size: 13))
                    if !c["why"].str.isEmpty { Text(c["why"].str).font(.system(size: 11.5)).foregroundStyle(Color.ink2) }
                }
                .padding(10).background(Color.brandSoft.opacity(0.6)).clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            }
            if !h["note"].str.isEmpty { Text("👅 " + h["note"].str).font(.system(size: 12)).foregroundStyle(Color.ink2) }
        }
    }
}

// MARK: - 菜谱本

struct RecipeBookView: View {
    @EnvironmentObject var butler: Butler
    @Environment(\.dismiss) private var dismiss
    @State private var open: JSONValue?
    let onNew: (String) -> Void      // "video" / "voice" / "photo"

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    HStack(spacing: 10) {
                        NewTile(icon: "link", title: "粘贴链接") { dismiss(); onNew("link") }
                        NewTile(icon: "film", title: "相册视频") { dismiss(); onNew("video") }
                        NewTile(icon: "mic", title: "录家传菜谱") { dismiss(); onNew("voice") }
                        NewTile(icon: "doc.text.viewfinder", title: "手写菜谱") { dismiss(); onNew("photo") }
                    }
                    if butler.book.isEmpty {
                        Text("还没有存菜谱。把抖音 / 小红书 / B 站的做菜链接、妈妈的拿手菜、手写的老菜谱交给管家，整理好后点「存进菜谱本」。")
                            .font(.system(size: 13)).foregroundStyle(Color.ink2).padding(.top, 20)
                    } else {
                        LazyVGrid(columns: [GridItem(.flexible(), spacing: 12), GridItem(.flexible(), spacing: 12)], spacing: 12) {
                            ForEach(Array(butler.book.enumerated()), id: \.offset) { _, d in
                                Button { open = d } label: { BookTile(doc: d) }.buttonStyle(.plain)
                            }
                        }
                    }
                }
                .padding(16)
            }
            .background(PageBackground())
            .navigationTitle("我的菜谱本").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
            .sheet(item: Binding(get: { open.map { BookItem(doc: $0) } }, set: { open = $0?.doc })) { item in
                NavigationStack {
                    ScrollView { RecipeDocCard(card: item.doc, full: true).padding(16) }
                        .background(PageBackground())
                        .toolbar {
                            ToolbarItem(placement: .confirmationAction) { Button("关闭") { open = nil } }
                            ToolbarItem(placement: .destructiveAction) {
                                Button(role: .destructive) { butler.removeFromBook(item.doc["id"].str); open = nil } label: { Image(systemName: "trash") }
                            }
                        }
                }
            }
        }
    }
}

private struct BookItem: Identifiable {
    let doc: JSONValue
    var id: String { doc["id"].str }
}

private struct NewTile: View {
    let icon: String
    let title: String
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            VStack(spacing: 8) {
                Image(systemName: icon).font(.system(size: 20, weight: .medium)).foregroundStyle(Color.brand)
                Text(title).font(.system(size: 12, weight: .semibold)).foregroundStyle(Color.ink)
            }
            .frame(maxWidth: .infinity).padding(.vertical, 14).surface()
        }
        .buttonStyle(.plain)
    }
}

private struct BookTile: View {
    @EnvironmentObject var butler: Butler
    let doc: JSONValue
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ZStack {
                if !doc["cover"].str.isEmpty, let img = butler.image(doc["cover"].str) {
                    Image(uiImage: img).resizable().scaledToFill()
                } else {
                    LinearGradient(colors: [Color.butterSoft, Color.brandSoft], startPoint: .topLeading, endPoint: .bottomTrailing)
                    Text(doc["source"].str == "voice" ? "🍲" : "🥘").font(.system(size: 40))
                }
            }
            .frame(height: 118).frame(maxWidth: .infinity).clipped()
            VStack(alignment: .leading, spacing: 3) {
                Text(doc["title"].str).font(.system(size: 14, weight: .semibold)).foregroundStyle(Color.ink).lineLimit(1)
                Text((doc["author"].str.isEmpty ? "" : doc["author"].str + " · ") + "\(doc["kcal_per_serving"].int) kcal/份")
                    .font(.system(size: 11)).foregroundStyle(Color.ink2).lineLimit(1)
            }
            .padding(10)
        }
        .surface()
    }
}

// MARK: - 录家传菜谱：管家用语音采访长辈

struct InterviewView: View {
    @EnvironmentObject var butler: Butler
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss
    @StateObject private var speech = SpeechInput()
    @State private var dish = ""
    @State private var who = "妈妈"
    @State private var started = false
    @State private var startIndex = 0
    @State private var holding = false
    @State private var spoken = ""
    @State private var tts = AVSpeechSynthesizer()

    private var thread: ArraySlice<ChatMessage> { butler.messages.suffix(from: min(startIndex, butler.messages.count)) }
    private var question: String {
        guard let m = thread.last(where: { $0.role == "assistant" }) else { return "" }
        return cleanAgentText(m.segments.filter { $0.kind == "text" }.map(\.text).joined())
    }
    /// 这一轮出错了（没网、余额不足…）：采访界面也要看得到，并能重试
    private var failure: String? {
        guard let m = thread.last, m.role == "assistant" else { return nil }
        return m.error
    }
    private var doc: JSONValue? {
        for m in thread.reversed() {
            if let c = m.segments.reversed().compactMap({ $0.card }).first(where: { $0["kind"].str == "recipe_doc" }) { return c }
        }
        return nil
    }

    var body: some View {
        NavigationStack {
            Group { if started { interview } else { setup } }
                .background(PageBackground())
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .cancellationAction) { Button(started ? "结束" : "取消") { tts.stopSpeaking(at: .immediate); dismiss() } }
                    ToolbarItem(placement: .principal) {
                        Text(started ? "\(who)的\(dish.trimmingCharacters(in: .whitespaces).isEmpty ? "拿手菜" : dish)" : "录家传菜谱").font(.system(size: 16, weight: .semibold))
                    }
                }
        }
        .onChange(of: butler.streaming) { _, s in
            if !s, started { speak(question) }
        }
    }

    private var setup: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("把手机交给家里人，管家会一句一句问，把「放一点」「炖烂就行」问成具体的克数和时间。")
                .font(.system(size: 14)).foregroundStyle(Color.ink2)
            TextField("什么菜？比如 红烧肉", text: $dish).font(.system(size: 20, weight: .semibold)).padding(14).surface()
            Text("谁来讲").font(.system(size: 13, weight: .semibold)).foregroundStyle(Color.ink2)
            HStack(spacing: 8) {
                ForEach(["妈妈", "爸爸", "外婆", "奶奶", "爷爷"], id: \.self) { w in
                    Button(w) { who = w }
                        .font(.system(size: 14, weight: .medium)).padding(.horizontal, 14).padding(.vertical, 8)
                        .foregroundStyle(who == w ? .white : Color.ink)
                        .background(who == w ? Color.brand : Color.fill).clipShape(Capsule())
                }
            }
            Spacer()
            Button {
                let d = dish.trimmingCharacters(in: .whitespaces)
                startIndex = butler.messages.count
                started = true
                butler.send("【录家传菜谱】菜名：\(d.isEmpty ? "一道拿手菜" : d)；讲的人：\(who)", image: nil, store: store)
            } label: { Label("开始", systemImage: "mic.fill") }
            .buttonStyle(PrimaryButton())
        }
        .padding(20)
    }

    private var interview: some View {
        VStack(spacing: 14) {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    if let d = doc { LiveRecipe(card: d) }
                    if butler.streaming {
                        HStack(spacing: 8) { ProgressView(); Text("管家在记…").font(.system(size: 14)).foregroundStyle(Color.ink2) }
                    } else if let e = failure {
                        VStack(alignment: .leading, spacing: 8) {
                            Label(e, systemImage: "exclamationmark.triangle").font(.system(size: 14)).foregroundStyle(Color.tomato)
                            Button("重试") { butler.retry(store: store) }.font(.system(size: 14, weight: .semibold)).foregroundStyle(Color.brand)
                        }
                        .padding(14).frame(maxWidth: .infinity, alignment: .leading).background(Color.tomatoSoft)
                        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                    } else if !question.isEmpty {
                        HStack(alignment: .top, spacing: 10) {
                            Text("🧑‍🍳").font(.system(size: 30))
                            Text(question).font(.system(size: 22, weight: .medium)).foregroundStyle(Color.ink).lineSpacing(5)
                        }
                        .padding(16).frame(maxWidth: .infinity, alignment: .leading).surface()
                        Button { speak(question) } label: { Label("再读一遍", systemImage: "speaker.wave.2") }
                            .font(.system(size: 13, weight: .medium)).foregroundStyle(Color.brand)
                    }
                }
                .padding(.horizontal, 16).padding(.top, 8)
            }
            if holding || speech.recording {
                Text(speech.text.isEmpty ? "在听…说完松开" : speech.text).font(.system(size: 17)).foregroundStyle(Color.ink)
                    .padding(14).frame(maxWidth: .infinity, alignment: .leading).background(Color.brandSoft)
                    .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous)).padding(.horizontal, 16)
            }
            if let e = speech.error { Text(e).font(.system(size: 12)).foregroundStyle(Color.tomato) }
            HStack(spacing: 18) {
                Button {
                    butler.send("\(who)：就这些了", image: nil, store: store)
                } label: { Text("讲完了").font(.system(size: 15, weight: .semibold)) }
                .buttonStyle(SoftButton()).frame(width: 96).disabled(butler.streaming)
                Circle().fill(holding ? Color.tomato : Color.brand).frame(width: 92, height: 92)
                    .overlay(Image(systemName: "mic.fill").font(.system(size: 34)).foregroundStyle(.white))
                    .scaleEffect(holding ? 1.12 : 1).animation(.spring(duration: 0.2), value: holding)
                    .shadow(color: Color.brand.opacity(0.35), radius: 14, y: 6)
                    .onLongPressGesture(minimumDuration: 0.15, maximumDistance: 80, perform: {}, onPressingChanged: { p in
                        if p {
                            guard !butler.streaming else { return }
                            tts.stopSpeaking(at: .immediate)
                            holding = true
                            UIImpactFeedbackGenerator(style: .medium).impactOccurred()
                            Task { await speech.start() }
                        } else if holding {
                            holding = false
                            Task {
                                let t = await speech.finish()
                                if !t.isEmpty { butler.send("\(who)：\(t)", image: nil, store: store) }
                            }
                        }
                    })
                Text("按住说").font(.system(size: 13)).foregroundStyle(Color.ink3).frame(width: 96)
            }
            .padding(.bottom, 16)
        }
    }

    private func speak(_ text: String) {
        guard !text.isEmpty, text != spoken else { return }
        spoken = text
        try? AVAudioSession.sharedInstance().setCategory(.playAndRecord, mode: .spokenAudio, options: [.defaultToSpeaker, .duckOthers])
        try? AVAudioSession.sharedInstance().setActive(true)
        let u = AVSpeechUtterance(string: text)
        u.voice = AVSpeechSynthesisVoice(language: "zh-CN")
        u.rate = 0.47
        tts.stopSpeaking(at: .immediate)
        tts.speak(u)
    }
}

/// 采访时上方的「菜谱正在成形」：用料一个个冒出来，问清楚的变绿
private struct LiveRecipe: View {
    let card: JSONValue
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(card["title"].str).font(.system(size: 17, weight: .bold)).foregroundStyle(Color.ink)
                Spacer()
                Text("第 \(max(card["version"].int, 1)) 版 · \(card["steps"].arr.count) 步").font(.system(size: 12)).foregroundStyle(Color.ink3)
            }
            ClarityBar(card: card)
            IngredientCloud(card: card)
        }
        .padding(14).surface()
        .animation(.spring(duration: 0.4), value: card["ingredients"].arr.count)
    }
}
