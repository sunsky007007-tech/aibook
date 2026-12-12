import AppKit
import Foundation
import Vision

guard CommandLine.arguments.count >= 2 else {
    fputs("usage: ocr image\n", stderr)
    exit(2)
}
let url = URL(fileURLWithPath: CommandLine.arguments[1])
guard let img = NSImage(contentsOf: url),
      let tiff = img.tiffRepresentation,
      let rep = NSBitmapImageRep(data: tiff),
      let cg = rep.cgImage else {
    fputs("unreadable image\n", stderr)
    exit(2)
}
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.usesLanguageCorrection = true
let handler = VNImageRequestHandler(cgImage: cg, options: [:])
try handler.perform([request])
let observations = (request.results ?? []).sorted {
    let row0 = Int(($0.boundingBox.midY * 50).rounded())
    let row1 = Int(($1.boundingBox.midY * 50).rounded())
    if row0 != row1 { return row0 > row1 }
    return $0.boundingBox.minX < $1.boundingBox.minX
}
for item in observations {
    if let text = item.topCandidates(1).first?.string.trimmingCharacters(in: .whitespacesAndNewlines),
       !text.isEmpty {
        print(text)
    }
}
