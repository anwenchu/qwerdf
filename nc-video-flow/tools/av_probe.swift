// Optional, on-device only. Reads one movie and emits timestamped observations, never a verdict.
import Foundation
import AVFoundation
import Speech
import Vision

// Never request authorization, fall back to the network, or read audio to check support.
func localRecognizer(_ locale: String) -> SFSpeechRecognizer? {
    guard SFSpeechRecognizer.authorizationStatus() == .authorized,
          let recognizer = SFSpeechRecognizer(locale: Locale(identifier: locale)),
          recognizer.isAvailable, recognizer.supportsOnDeviceRecognition else { return nil }
    return recognizer
}

func recognize(_ url: URL, locale: String) -> [String:Any] {
    guard let recognizer = localRecognizer(locale) else { return ["state":"on_device_unavailable"] }
    let request = SFSpeechURLRecognitionRequest(url:url)
    request.requiresOnDeviceRecognition = true
    request.shouldReportPartialResults = false
    var result: [String:Any] = ["state":"timeout"]
    var finished = false
    let task = recognizer.recognitionTask(with:request) { response, error in
        if let response = response, response.isFinal {
            let words = response.bestTranscription.segments.map { x in
                ["word":x.substring,"start":x.timestamp,"end":x.timestamp+x.duration,
                 "confidence":x.confidence] as [String:Any]
            }
            result = ["state":"measured","words":words,"on_device":true,"locale":locale]
            finished = true
        } else if error != nil {
            result = ["state":"unavailable"]
            finished = true
        }
    }
    let deadline = Date().addingTimeInterval(30)
    while !finished && Date() < deadline {
        RunLoop.current.run(until:Date().addingTimeInterval(0.07))
    }
    task.cancel()
    return result
}

func faces(_ url: URL, start: Double, end: Double) throws -> [[String:Any]] {
    let asset = AVURLAsset(url:url)
    guard let track = asset.tracks(withMediaType:.video).first else {return []}
    let reader = try AVAssetReader(asset:asset)
    let output = AVAssetReaderTrackOutput(track:track, outputSettings:[
        kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA)])
    guard reader.canAdd(output) else { return [] }
    reader.add(output)
    reader.timeRange = CMTimeRange(start:CMTime(seconds:start,preferredTimescale:600),
                                   end:CMTime(seconds:end,preferredTimescale:600))
    guard reader.startReading() else {return []}
    let t = track.preferredTransform
    let orient:CGImagePropertyOrientation = t.b > 0.9 ? .right : t.b < -0.9 ? .left : t.a < -0.9 ? .down : .up
    let display = CGRect(origin:.zero, size:track.naturalSize).applying(t)
    guard display.width > 0, display.height > 0 else { return [] }
    var frames = [[String:Any]]()
    var next = start
    while let sample = output.copyNextSampleBuffer() {
        let pts = CMSampleBufferGetPresentationTimeStamp(sample).seconds
        guard pts.isFinite, pts >= start, pts < end, pts >= next-0.0001,
              let pixel = CMSampleBufferGetImageBuffer(sample) else { continue }
        next = start + (floor((pts-start)*10+0.001)+1)/10
        try autoreleasepool {
            let request = VNDetectFaceLandmarksRequest()
            request.preferBackgroundProcessing = true
            try VNImageRequestHandler(cvPixelBuffer:pixel,orientation:orient).perform([request])
            var found = [[String:Double]]()
            for face in request.results ?? [] {
                guard let lips = face.landmarks?.innerLips?.normalizedPoints, lips.count >= 6 else { continue }
                let box = face.boundingBox
                let width = (lips.map{$0.x}.max()! - lips.map{$0.x}.min()!) * box.width
                let height = (lips.map{$0.y}.max()! - lips.map{$0.y}.min()!) * box.height
                if width > 0 {
                    found.append(["x":box.midX,"y":1-box.midY,"w":box.width,
                                  "open":height/width*display.height/display.width])
                }
            }
            frames.append(["time":pts, "faces":found])
        }
    }
    return reader.status == .completed ? frames : []
}
let args = CommandLine.arguments
if args.count == 3 && args[1] == "check" {
    let state = localRecognizer(args[2]) == nil ? "unavailable" : "ready"
    FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject:["state":state]))
    exit(0)
}
guard args.count == 4 || args.count == 5 else { exit(2) }
let url = URL(fileURLWithPath:args[2])
var data = [String:Any]()
if args[1] == "speech" && args.count == 4 {
    data = recognize(url,locale:args[3])
} else if args[1] == "faces" && args.count == 5, let a=Double(args[3]), let b=Double(args[4]),
          a.isFinite, b.isFinite, a >= 0, b>a, b-a <= 61 {
    do {
        let frames = try faces(url,start:a,end:b)
        data = ["state":frames.isEmpty ? "unavailable" : "measured","frames":frames]
    }
    catch {data = ["state":"unavailable"]}
} else {exit(2)}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject:data, options:[.sortedKeys]))
