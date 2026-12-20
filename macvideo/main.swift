// reach-video: captures one display with ScreenCaptureKit, encodes it with the
// Mac's hardware H.264 encoder (VideoToolbox), and writes the result to stdout
// for the Python helper to forward to the phone.
//
// NOT YET COMPILED OR RUN (written on Linux). Build on the Mac with:
//     swiftc -O -swift-version 5 macvideo/main.swift -o .build/reach-video
//
// stdout: a sequence of records, each  <u8 type><u32 little-endian length><payload>
//   1  config   JSON {"family":"h264","codec":"avc1.xxxxxx","width":W,"height":H,
//                     "description":"<base64 avcC>"}
//   2  frame    <u8 flags (bit0 = keyframe)><u64 LE timestamp in microseconds><AVCC data>
//   3  stats    JSON {"fps":N,"kbps":N}   once a second
//   4  cursor   JSON {"png":"<base64>","w":pt,"h":pt,"hx":pt,"hy":pt}  when the shape changes
// stdin: one JSON object per line
//   {"cmd":"keyframe"}            next frame is a keyframe (re-sends the last frame if idle)
//   {"cmd":"bitrate","bps":N}     change the target bitrate
// Closing stdin makes the process exit. Logs go to stderr.
//
// The pointer is deliberately left out of the video: the phone draws it
// itself so it moves with no delay, using the shapes from record type 4.

import AppKit
import CoreMedia
import Foundation
import ScreenCaptureKit
import VideoToolbox

// ---------------------------------------------------------------- plumbing

func log(_ s: String) {
    FileHandle.standardError.write(("reach-video: " + s + "\n").data(using: .utf8)!)
}

let stdoutHandle = FileHandle.standardOutput
let outQueue = DispatchQueue(label: "reach.out")

func emit(_ type: UInt8, _ payload: Data) {
    var record = Data(capacity: payload.count + 5)
    record.append(type)
    var len = UInt32(payload.count).littleEndian
    withUnsafeBytes(of: &len) { record.append(contentsOf: $0) }
    record.append(payload)
    outQueue.async {
        do { try stdoutHandle.write(contentsOf: record) } catch { exit(0) }   // reader went away
    }
}

func emitJSON(_ type: UInt8, _ obj: [String: Any]) {
    if let d = try? JSONSerialization.data(withJSONObject: obj) { emit(type, d) }
}

func arg(_ name: String, _ fallback: Int) -> Int {
    let a = CommandLine.arguments
    if let i = a.firstIndex(of: "--" + name), i + 1 < a.count, let v = Int(a[i + 1]) { return v }
    return fallback
}

// ----------------------------------------------------------------- encoder

final class Encoder {
    private var session: VTCompressionSession?
    private var lastDescription: Data?
    var forceKey = true
    private let lock = NSLock()
    private var frames = 0
    private var bytes = 0

    init(width: Int, height: Int, fps: Int, bitrate: Int) throws {
        var s: VTCompressionSession?
        // Low-latency rate control keeps the encoder from buffering frames.
        let lowLatency = [kVTVideoEncoderSpecification_EnableLowLatencyRateControl as String: true] as CFDictionary
        var status = VTCompressionSessionCreate(
            allocator: nil, width: Int32(width), height: Int32(height),
            codecType: kCMVideoCodecType_H264, encoderSpecification: lowLatency,
            imageBufferAttributes: nil, compressedDataAllocator: nil,
            outputCallback: nil, refcon: nil, compressionSessionOut: &s)
        if status != noErr || s == nil {
            log("low-latency encoder unavailable (\(status)); using the default encoder")
            status = VTCompressionSessionCreate(
                allocator: nil, width: Int32(width), height: Int32(height),
                codecType: kCMVideoCodecType_H264, encoderSpecification: nil,
                imageBufferAttributes: nil, compressedDataAllocator: nil,
                outputCallback: nil, refcon: nil, compressionSessionOut: &s)
        }
        guard status == noErr, let sess = s else {
            throw NSError(domain: "reach", code: Int(status),
                          userInfo: [NSLocalizedDescriptionKey: "VTCompressionSessionCreate failed: \(status)"])
        }
        session = sess
        set(kVTCompressionPropertyKey_RealTime, kCFBooleanTrue)
        set(kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse)
        set(kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_High_AutoLevel)
        set(kVTCompressionPropertyKey_MaxKeyFrameInterval, NSNumber(value: 1_000_000))
        set(kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: fps))
        setBitrate(bitrate)
        VTCompressionSessionPrepareToEncodeFrames(sess)
    }

    private func set(_ key: CFString, _ value: CFTypeRef) {
        guard let sess = session else { return }
        let st = VTSessionSetProperty(sess, key: key, value: value)
        if st != noErr { log("could not set \(key): \(st)") }
    }

    func setBitrate(_ bps: Int) {
        set(kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: max(200_000, bps)))
    }

    func encode(_ pixelBuffer: CVPixelBuffer, pts: CMTime) {
        guard let sess = session else { return }
        var props: CFDictionary?
        if forceKey {
            props = [kVTEncodeFrameOptionKey_ForceKeyFrame as String: true] as CFDictionary
            forceKey = false
        }
        let st = VTCompressionSessionEncodeFrame(
            sess, imageBuffer: pixelBuffer, presentationTimeStamp: pts, duration: .invalid,
            frameProperties: props, infoFlagsOut: nil
        ) { [weak self] status, _, sample in
            guard status == noErr, let sample = sample else { return }
            self?.handle(sample)
        }
        if st != noErr { log("encode failed: \(st)") }
    }

    private func handle(_ sample: CMSampleBuffer) {
        guard CMSampleBufferDataIsReady(sample), let block = CMSampleBufferGetDataBuffer(sample) else { return }
        let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false) as? [[CFString: Any]]
        let notSync = (attachments?.first?[kCMSampleAttachmentKey_NotSync] as? Bool) ?? false
        let isKey = !notSync
        if isKey, let fmt = CMSampleBufferGetFormatDescription(sample) { emitConfig(fmt) }

        let length = CMBlockBufferGetDataLength(block)
        guard length > 0 else { return }
        var payload = Data(count: 9 + length)
        payload[0] = isKey ? 1 : 0
        let seconds = CMTimeGetSeconds(CMSampleBufferGetPresentationTimeStamp(sample))
        var micros = UInt64(max(0, seconds.isFinite ? seconds : 0) * 1_000_000).littleEndian
        withUnsafeBytes(of: &micros) { payload.replaceSubrange(1..<9, with: $0) }
        let copied = payload.withUnsafeMutableBytes { raw -> OSStatus in
            CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length,
                                       destination: raw.baseAddress!.advanced(by: 9))
        }
        guard copied == noErr else { return }
        emit(2, payload)
        lock.lock(); frames += 1; bytes += length; lock.unlock()
    }

    private func emitConfig(_ fmt: CMFormatDescription) {
        guard let desc = avcC(fmt), desc.count > 4 else { log("no avcC in format description"); return }
        if desc == lastDescription { return }
        lastDescription = desc
        let dims = CMVideoFormatDescriptionGetDimensions(fmt)
        emitJSON(1, [
            "family": "h264",
            "codec": String(format: "avc1.%02x%02x%02x", desc[1], desc[2], desc[3]),
            "width": Int(dims.width), "height": Int(dims.height),
            "description": desc.base64EncodedString(),
        ])
    }

    /// The decoder configuration record, as stored in MP4 files.
    private func avcC(_ fmt: CMFormatDescription) -> Data? {
        if let atoms = CMFormatDescriptionGetExtension(
            fmt, extensionKey: kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms) as? [String: Any],
           let d = atoms["avcC"] as? Data {
            return d
        }
        // Fall back to building it from the parameter sets.
        var sps: UnsafePointer<UInt8>?
        var spsSize = 0
        var pps: UnsafePointer<UInt8>?
        var ppsSize = 0
        guard CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                fmt, parameterSetIndex: 0, parameterSetPointerOut: &sps, parameterSetSizeOut: &spsSize,
                parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil) == noErr,
              CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                fmt, parameterSetIndex: 1, parameterSetPointerOut: &pps, parameterSetSizeOut: &ppsSize,
                parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil) == noErr,
              let s = sps, let p = pps, spsSize >= 4 else { return nil }
        var d = Data([1, s[1], s[2], s[3], 0xFF, 0xE1])
        d.append(UInt8(spsSize >> 8)); d.append(UInt8(spsSize & 0xFF))
        d.append(UnsafeBufferPointer(start: s, count: spsSize))
        d.append(1)
        d.append(UInt8(ppsSize >> 8)); d.append(UInt8(ppsSize & 0xFF))
        d.append(UnsafeBufferPointer(start: p, count: ppsSize))
        return d
    }

    func takeStats() -> (Int, Int) {
        lock.lock(); defer { lock.unlock() }
        let r = (frames, bytes)
        frames = 0; bytes = 0
        return r
    }
}

// ----------------------------------------------------------------- capture

final class Capture: NSObject, SCStreamOutput, SCStreamDelegate {
    private var stream: SCStream?
    private let encoder: Encoder
    let queue = DispatchQueue(label: "reach.capture")
    private var last: CVPixelBuffer?

    init(encoder: Encoder) { self.encoder = encoder }

    func start(displayID: CGDirectDisplayID, width: Int, height: Int, fps: Int) async throws {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first(where: { $0.displayID == displayID }) ?? content.displays.first else {
            throw NSError(domain: "reach", code: 1, userInfo: [NSLocalizedDescriptionKey: "no display to capture"])
        }
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let cfg = SCStreamConfiguration()
        cfg.width = width
        cfg.height = height
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
        cfg.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        cfg.showsCursor = false
        cfg.queueDepth = 3
        let s = SCStream(filter: filter, configuration: cfg, delegate: self)
        try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        try await s.startCapture()
        stream = s
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, sampleBuffer.isValid else { return }
        // Only complete frames carry pixels; idle frames mean nothing changed.
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false)
                as? [[SCStreamFrameInfo: Any]],
              let raw = attachments.first?[SCStreamFrameInfo.status] as? Int,
              SCFrameStatus(rawValue: raw) == .complete,
              let pixelBuffer = sampleBuffer.imageBuffer else { return }
        last = pixelBuffer
        encoder.encode(pixelBuffer, pts: sampleBuffer.presentationTimeStamp)
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        log("capture stopped: \(error.localizedDescription)")
        exit(3)
    }

    /// A new viewer needs a keyframe now, even if the screen is not changing.
    func requestKeyframe() {
        queue.async {
            self.encoder.forceKey = true
            self.queue.asyncAfter(deadline: .now() + 0.05) {
                if self.encoder.forceKey, let pb = self.last {
                    self.encoder.encode(pb, pts: CMClockGetTime(CMClockGetHostTimeClock()))
                }
            }
        }
    }
}

// ------------------------------------------------------------ cursor shape

var lastCursorHash = 0

func pollCursor() {
    guard let cursor = NSCursor.currentSystem else { return }
    let image = cursor.image
    guard let tiff = image.tiffRepresentation else { return }
    let h = tiff.hashValue
    if h == lastCursorHash { return }
    lastCursorHash = h
    guard let rep = NSBitmapImageRep(data: tiff),
          let png = rep.representation(using: .png, properties: [:]) else { return }
    emitJSON(4, [
        "png": png.base64EncodedString(),
        "w": Double(image.size.width), "h": Double(image.size.height),
        "hx": Double(cursor.hotSpot.x), "hy": Double(cursor.hotSpot.y),
    ])
}

// -------------------------------------------------------------------- main

signal(SIGPIPE, SIG_IGN)

let displayID = CGDirectDisplayID(arg("display", Int(CGMainDisplayID())))
let width = max(320, arg("width", 1920) & ~1)       // H.264 needs even sizes
let height = max(200, arg("height", 1200) & ~1)
let fps = min(120, max(5, arg("fps", 60)))
let bitrate = arg("bitrate", 8_000_000)
let wantCursor = arg("cursor", 1) != 0

var capture: Capture?
var encoder: Encoder?
var timers: [DispatchSourceTimer] = []

Task {
    do {
        let enc = try Encoder(width: width, height: height, fps: fps, bitrate: bitrate)
        let cap = Capture(encoder: enc)
        try await cap.start(displayID: displayID, width: width, height: height, fps: fps)
        encoder = enc
        capture = cap
        log("capturing display \(displayID) at \(width)x\(height), \(fps) fps, \(bitrate / 1000) kbps")
    } catch {
        log("could not start: \(error.localizedDescription)")
        exit(2)
    }
}

// Commands from the helper.
Thread.detachNewThread {
    while let line = readLine(strippingNewline: true) {
        guard let data = line.data(using: .utf8),
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let cmd = obj["cmd"] as? String else { continue }
        if cmd == "keyframe" {
            capture?.requestKeyframe()
        } else if cmd == "bitrate", let bps = obj["bps"] as? Int {
            capture?.queue.async { encoder?.setBitrate(bps) }
        }
    }
    exit(0)   // stdin closed: the helper is gone
}

let statsTimer = DispatchSource.makeTimerSource(queue: .main)
statsTimer.schedule(deadline: .now() + 1, repeating: 1.0)
statsTimer.setEventHandler {
    if let (f, b) = encoder?.takeStats() { emitJSON(3, ["fps": f, "kbps": b * 8 / 1000]) }
}
statsTimer.resume()
timers.append(statsTimer)

if wantCursor {
    _ = NSApplication.shared
    let cursorTimer = DispatchSource.makeTimerSource(queue: .main)
    cursorTimer.schedule(deadline: .now() + 0.2, repeating: .milliseconds(60))
    cursorTimer.setEventHandler { pollCursor() }
    cursorTimer.resume()
    timers.append(cursorTimer)
}

dispatchMain()
