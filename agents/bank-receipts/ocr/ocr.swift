// ocr.swift — on-device OCR via Apple Vision. Usage: swift ocr.swift <img1> [img2 ...]
// Prints per image: "===FILE=== <path>", the recognized lines, then "===END===".
import Foundation
import Vision
import AppKit

func ocr(_ path: String) -> [String] {
    guard let img = NSImage(contentsOfFile: path),
          let tiff = img.tiffRepresentation,
          let bmp = NSBitmapImageRep(data: tiff),
          let cg = bmp.cgImage else {
        return ["<could not load image>"]
    }
    var lines: [String] = []
    let req = VNRecognizeTextRequest { request, _ in
        guard let obs = request.results as? [VNRecognizedTextObservation] else { return }
        for o in obs {
            if let top = o.topCandidates(1).first {
                lines.append(top.string)
            }
        }
    }
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = false
    let handler = VNImageRequestHandler(cgImage: cg, options: [:])
    try? handler.perform([req])
    return lines
}

let args = Array(CommandLine.arguments.dropFirst())
for path in args {
    print("===FILE=== \(path)")
    for line in ocr(path) { print(line) }
    print("===END===")
}
