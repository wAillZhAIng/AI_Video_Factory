import Foundation
import Vision
import ImageIO

// One offline Vision process serves the complete source stream, not one process per frame.
while let line = readLine() {
    do {
        guard let data = line.data(using: .utf8),
              let input = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let path = input["path"] as? String else {
            throw NSError(domain: "SubtitleOCR", code: 1)
        }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.usesLanguageCorrection = false
        request.minimumTextHeight = 0.012
        if #available(macOS 13.0, *) { request.automaticallyDetectsLanguage = true }
        let handler = VNImageRequestHandler(url: URL(fileURLWithPath: path), options: [:])
        try handler.perform([request])
        let rows: [[String: Any]] = (request.results ?? []).compactMap { observation in
            guard let candidate = observation.topCandidates(1).first else { return nil }
            let box = observation.boundingBox
            return ["text": candidate.string, "confidence": Double(candidate.confidence),
                    "box": [Double(box.minX), Double(1 - box.maxY), Double(box.maxX), Double(1 - box.minY)]]
        }
        let response = try JSONSerialization.data(withJSONObject: ["status": "READY", "observations": rows], options: [.sortedKeys])
        print(String(decoding: response, as: UTF8.self))
    } catch {
        let response = try! JSONSerialization.data(withJSONObject: ["status": "FAILED", "error_code": "SUBTITLE_LOCAL_OCR_FAILED"], options: [.sortedKeys])
        print(String(decoding: response, as: UTF8.self))
    }
    fflush(stdout)
}
