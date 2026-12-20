// Pure scrapbook geometry and conservative EXIF repair policy. No identities are inferred.
import Foundation
import CoreGraphics

struct FacePose {
    let confidence: Double, area: Double, roll: Double?
}
func orientationMode(tag: Int, raw: [FacePose], metadata: [FacePose]) -> String {
    guard [3, 6, 8].contains(tag) else { return "metadata" }
    func upright(_ faces: [FacePose], degrees: Double) -> Double {
        return faces.compactMap { face -> Double? in
            guard face.confidence >= 0.70, face.area >= 0.005,
                  let roll = face.roll, abs(roll) <= degrees * .pi / 180 else { return nil }
            return face.confidence * sqrt(face.area)
        }.max() ?? 0
    }
    let evidence = upright(raw, degrees: 30)
    return evidence > 0 && upright(metadata, degrees: 45) < evidence * 0.35 ? "pixels" : "metadata"
}
// Restrict the scene fallback to possible double rotations. A detected
// upright face in the camera's rendering always vetoes a scene-only change.
func needsSkyCheck(tag: Int, width: Int, height: Int, metadata: [FacePose]) -> Bool {
    guard [6, 8].contains(tag), height > width else { return false }
    return !metadata.contains { face in
        guard face.confidence >= 0.5 else { return false }
        guard let roll = face.roll else { return true }
        return abs(roll) <= .pi / 4
    }
}

// Vision recognizes sky even in sideways scenes. Require a broad band of
// blue across the top of the raw image, clearly stronger than either side.
// The raster is square, top row first, sRGB with four bytes per pixel.
func hasSkyAboveScene(_ rgba: [UInt8], size: Int) -> Bool {
    guard size >= 4, size % 4 == 0, rgba.count == size * size * 4 else { return false }
    let band = size / 4
    var top = 0, bottom = 0, left = 0, right = 0
    for y in 0..<size {
        for x in 0..<size {
            let i = (y * size + x) * 4
            let r = Int(rgba[i]), g = Int(rgba[i+1]), b = Int(rgba[i+2])
            guard b > 125, b - r > 35, b - g > 12, g > r else { continue }
            if y < band { top += 1 }
            if y >= size - band { bottom += 1 }
            if x < band { left += 1 }
            if x >= size - band { right += 1 }
        }
    }
    let area = size * band
    return top * 100 >= 65 * area && bottom * 100 <= 15 * area
        && (top - max(left, right)) * 100 >= 20 * area
}

struct PrintPlacement {
    let index: Int, center: CGPoint, size: CGSize, angle: CGFloat
    var bounds: CGRect {
        let w = abs(cos(angle)) * size.width + abs(sin(angle)) * size.height
        let h = abs(sin(angle)) * size.width + abs(cos(angle)) * size.height
        return CGRect(x: center.x-w/2, y: center.y-h/2, width: w, height: h)
    }
}
func scrapbookLayout(_ aspects: [CGFloat], seed: UInt64) -> [PrintPlacement] {
    let portraits = aspects.indices.filter { aspects[$0] < 0.9 }
    let landscapes = aspects.indices.filter { aspects[$0] >= 0.9 }
    // Slots vary by the actual photo shapes, rather than rotating/cropping a photo to fit.
    var slots: [(Int, CGFloat, CGFloat, CGFloat, CGFloat)] = []
    let n = aspects.count
    if n == 2 {
        slots = [(0, 555, 510, 820, 740), (1, 1370, 505, 820, 720)]
    } else if n == 3 || portraits.count >= 3 {
        let ordered = portraits + landscapes
        let step = n == 3 ? CGFloat(590) : CGFloat(450)
        for (j, i) in ordered.enumerated() {
            slots.append((i, 960 + (CGFloat(j)-CGFloat(n-1)/2)*step,
                          [510, 540, 485, 520][j], n == 3 ? 550 : 410, 720))
        }
    } else if portraits.count == 2 {
        slots = [(portraits[0], 320, 515, 420, 740), (landscapes[0], 970, 735, 800, 325),
                 (landscapes[1], 985, 292, 780, 330), (portraits[1], 1630, 490, 410, 730)]
    } else if portraits.count == 1 {
        slots = [(portraits[0], 330, 510, 450, 740), (landscapes[0], 905, 725, 570, 330),
                 (landscapes[1], 1515, 720, 570, 340), (landscapes[2], 1190, 285, 840, 330)]
    } else {
        slots = [(0, 535, 730, 820, 340), (1, 1390, 705, 810, 340),
                 (2, 485, 285, 760, 335), (3, 1305, 295, 850, 335)]
    }
    var state = seed == 0 ? 17 : seed
    func random() -> CGFloat {
        state = state &* 6364136223846793005 &+ 1442695040888963407
        return CGFloat((state >> 32) % 1000) / 999
    }
    return slots.enumerated().map { order, slot in
        let (i, x, y, maxWidth, maxHeight) = slot
        let aspect = aspects[i]
        let h = min(maxHeight, maxWidth/aspect), w = h*aspect
        let angle = (CGFloat(order % 2 == 0 ? -1 : 1) * (2.0 + random()*2.0)) * .pi/180
        let size = CGSize(width: w+30, height: h+82)
        var center = CGPoint(x: x + (random()-0.5)*12, y: y + (random()-0.5)*10)
        let candidate = PrintPlacement(index:i, center:center, size:size, angle:angle).bounds
        center.x += max(0, 42-candidate.minX) - max(0, candidate.maxX-1878)
        center.y += max(0, 40-candidate.minY) - max(0, candidate.maxY-958)
        return PrintPlacement(index:i, center:center, size:size, angle:angle)
    }
}
