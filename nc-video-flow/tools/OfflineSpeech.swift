// Optional on-device transcript helper. A transcript is not an audio review.
import Foundation
import Speech

func emit(_ value: [String: Any], exitCode: Int32 = 0) -> Never {
    let data = (try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])) ?? Data("{}".utf8)
    FileHandle.standardOutput.write(data + Data("\n".utf8))
    exit(exitCode)
}

func authorization() -> String {
    switch SFSpeechRecognizer.authorizationStatus() {
    case .notDetermined: return "not_determined"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .authorized: return "authorized"
    @unknown default: return "unknown"
    }
}

let args = Array(CommandLine.arguments.dropFirst())
guard args.count >= 2, ["check", "authorize", "transcribe"].contains(args[0]) else {
    emit(["error": "用法：check|authorize 语言代码，或 transcribe 语言代码 本地音频文件"], exitCode: 2)
}
let mode = args[0], locale = args[1]
guard let recognizer = SFSpeechRecognizer(locale: Locale(identifier: locale)) else {
    emit(["locale": locale, "error": "该语言没有语音识别器"], exitCode: 2)
}
if mode == "check" {
    emit(["locale": locale, "authorization": authorization(), "on_device": recognizer.supportsOnDeviceRecognition,
          "available": recognizer.isAvailable])
}
if mode == "authorize" {
    // This is the only command that may ask the user for OS permission.
    let answerLock = NSLock()
    var answered = false
    SFSpeechRecognizer.requestAuthorization { _ in answerLock.lock(); answered = true; answerLock.unlock() }
    let deadline = Date().addingTimeInterval(120)
    while Date() < deadline {
        answerLock.lock(); let done = answered; answerLock.unlock()
        if done { emit(["authorization": authorization()]) }
        RunLoop.current.run(until: Date().addingTimeInterval(0.1))
    }
    emit(["authorization": "timeout"], exitCode: 1)
}
guard args.count == 3 else { emit(["error": "需要一个本地音频文件"], exitCode: 2) }
guard authorization() == "authorized" else {
    emit(["authorization": authorization(), "error": "尚未获得语音识别权限；未读取音频"], exitCode: 1)
}
guard recognizer.isAvailable && recognizer.supportsOnDeviceRecognition else {
    emit(["locale": locale, "error": "该语言当前不可设备端识别；未读取音频"], exitCode: 1)
}
let fileURL = URL(fileURLWithPath: args[2]).standardizedFileURL
var isDirectory: ObjCBool = false
guard FileManager.default.fileExists(atPath: fileURL.path, isDirectory: &isDirectory), !isDirectory.boolValue,
      FileManager.default.isReadableFile(atPath: fileURL.path) else {
    emit(["error": "本地音频文件不可读取"], exitCode: 2)
}
let request = SFSpeechURLRecognitionRequest(url: fileURL)
request.requiresOnDeviceRecognition = true
request.shouldReportPartialResults = false
let queue = OperationQueue()
queue.maxConcurrentOperationCount = 1
recognizer.queue = queue
let lock = NSLock()
var output: [String: Any]? = nil
let task = recognizer.recognitionTask(with: request) { result, error in
    lock.lock(); defer { lock.unlock() }
    if output != nil { return }
    if let result = result, result.isFinal {
        let segments = result.bestTranscription.segments.map {
            ["text": $0.substring, "start": $0.timestamp, "duration": $0.duration, "confidence": $0.confidence] as [String: Any]
        }
        output = ["locale": locale, "on_device": true, "text": result.bestTranscription.formattedString,
                  "segments": segments, "note": "自动转录需人工或模型核对，不代表已试听或质量通过"]
    } else if let error = error {
        output = ["error": "设备端转录未完成", "error_code": (error as NSError).code]
    }
}
let deadline = Date().addingTimeInterval(120)
while Date() < deadline {
    lock.lock(); let result = output; lock.unlock()
    if let result = result { emit(result, exitCode: result["error"] == nil ? 0 : 1) }
    RunLoop.current.run(until: Date().addingTimeInterval(0.1))
}
task.cancel()
emit(["error": "设备端转录超时"], exitCode: 1)
