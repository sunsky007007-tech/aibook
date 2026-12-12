import AVFoundation
import Foundation

struct Item: Decodable {
    let id: Int
    let speech: String
}

let args = CommandLine.arguments
guard args.count >= 3 else {
    fputs("usage: synth speeches.json outdir\n", stderr)
    exit(1)
}
let items = try JSONDecoder().decode([Item].self, from: Data(contentsOf: URL(fileURLWithPath: args[1])))
let outDir = args[2]
let voices = AVSpeechSynthesisVoice.speechVoices()
guard let voice = voices.first(where: { $0.identifier == "com.apple.siri.natural.Linfei" })
        ?? voices.first(where: { $0.identifier.localizedCaseInsensitiveContains("linfei") }) else {
    let listed = voices.filter { $0.language.hasPrefix("zh") }.map { "\($0.identifier) \($0.name)" }.joined(separator: "\n")
    fputs("Linfei voice is not installed\n\(listed)\n", stderr)
    exit(2)
}
try FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)

func writeWav(_ path: String, _ samples: [Float], _ sampleRate: Int) throws {
    var data = Data()
    data.reserveCapacity(44 + samples.count * 2)
    func str(_ s: String) { data.append(contentsOf: s.utf8) }
    func u32(_ v: UInt32) { var x = v.littleEndian; withUnsafeBytes(of: &x) { data.append(contentsOf: $0) } }
    func u16(_ v: UInt16) { var x = v.littleEndian; withUnsafeBytes(of: &x) { data.append(contentsOf: $0) } }
    let nbytes = samples.count * 2
    str("RIFF"); u32(UInt32(36 + nbytes)); str("WAVE")
    str("fmt "); u32(16); u16(1); u16(1)
    u32(UInt32(sampleRate)); u32(UInt32(sampleRate * 2)); u16(2); u16(16)
    str("data"); u32(UInt32(nbytes))
    for sample in samples {
        let clipped = max(-1.0, min(1.0, Double(sample)))
        var value = Int16(clipped * 32767).littleEndian
        withUnsafeBytes(of: &value) { data.append(contentsOf: $0) }
    }
    try data.write(to: URL(fileURLWithPath: path))
}

func speak(_ text: String, timeout: TimeInterval) -> [Float] {
    let synth = AVSpeechSynthesizer()
    let utterance = AVSpeechUtterance(string: text)
    utterance.voice = voice
    utterance.rate = 0.45
    utterance.pitchMultiplier = 1.0
    utterance.preUtteranceDelay = 0
    utterance.postUtteranceDelay = 0
    var samples: [Float] = []
    var done = false
    synth.write(utterance) { buffer in
        guard let pcm = buffer as? AVAudioPCMBuffer else { done = true; return }
        if pcm.frameLength == 0 { done = true; return }
        if let channel = pcm.floatChannelData {
            let count = Int(pcm.frameLength)
            samples.append(contentsOf: UnsafeBufferPointer(start: channel[0], count: count))
        }
    }
    let deadline = Date().addingTimeInterval(timeout)
    while !done && Date() < deadline {
        RunLoop.current.run(mode: .default, before: Date(timeIntervalSinceNow: 0.05))
    }
    return done ? samples : []
}

var failed: [Int] = []
let started = Date()
for (index, item) in items.enumerated() {
    let path = String(format: "%@/%04d.wav", outDir, item.id)
    if FileManager.default.fileExists(atPath: path),
       let size = (try? FileManager.default.attributesOfItem(atPath: path)[.size] as? Int),
       size > 1000 {
        continue
    }
    let timeout = max(25.0, Double(item.speech.count) * 0.35)
    var samples = speak(item.speech, timeout: timeout)
    if samples.count < 4800 { samples = speak(item.speech, timeout: timeout) }
    if samples.count < 4800 {
        fputs("FAIL id=\(item.id) \(item.speech.prefix(40))\n", stderr)
        failed.append(item.id)
        continue
    }
    try writeWav(path, samples, 48000)
    if index % 10 == 0 || index == items.count - 1 {
        fputs(String(format: "ok %d/%d elapsed=%.0fs\n", index + 1, items.count, Date().timeIntervalSince(started)), stderr)
    }
}
if !failed.isEmpty {
    fputs("FAILED \(failed)\n", stderr)
    exit(3)
}
fputs("ALL_OK \(items.count)\n", stderr)
