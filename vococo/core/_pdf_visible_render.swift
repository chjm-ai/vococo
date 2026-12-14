// 只渲染可见页面像素，不提取 PDF 底层文字、元数据或嵌入对象。
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let inputLimit = 16 * 1024 * 1024
let imageLimit = 1024 * 1024
let renderEdge: CGFloat = 1568

enum Rejected: Error {
    case invalid, layered, tooLarge
}

struct Preview: Encodable {
    let mediaType: String
    let data: String
}

func entryExists(_ dictionary: CGPDFDictionaryRef?, _ key: String) -> Bool {
    guard let dictionary else { return false }
    var value: CGPDFObjectRef?
    return CGPDFDictionaryGetObject(dictionary, key, &value)
}

func raster(_ page: CGPDFPage) throws -> CGImage {
    // CGPDFPage 不绘制批注。拒绝这类页面，避免遗漏覆盖在底图上的遮罩。
    if entryExists(page.dictionary, "Annots") { throw Rejected.layered }
    let box = page.getBoxRect(.cropBox)
    guard box.width.isFinite, box.height.isFinite, box.width > 0, box.height > 0 else {
        throw Rejected.invalid
    }
    let rotated = abs(page.rotationAngle / 90) % 2 == 1
    let width = rotated ? box.height : box.width
    let height = rotated ? box.width : box.height
    let scale = min(2, renderEdge / max(width, height))
    let w = max(1, Int(ceil(width * scale)))
    let h = max(1, Int(ceil(height * scale)))
    guard let context = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else {
        throw Rejected.invalid
    }
    let canvas = CGRect(origin: .zero, size: CGSize(width: w, height: h))
    context.setFillColor(gray: 1, alpha: 1)
    context.fill(canvas)
    // getDrawingTransform 只会缩小，手动应用放大倍数才能覆盖预览画布。
    context.scaleBy(x: scale, y: scale)
    let logical = CGRect(origin: .zero, size: CGSize(width: width, height: height))
    context.clip(to: logical)
    context.concatenate(page.getDrawingTransform(.cropBox, rect: logical, rotate: 0, preserveAspectRatio: true))
    context.drawPDFPage(page)
    guard let result = context.makeImage() else { throw Rejected.invalid }
    return result
}

func encode(_ image: CGImage) throws -> Preview {
    for (type, mime, quality) in [(UTType.png, "image/png", 1.0), (UTType.jpeg, "image/jpeg", 0.85),
                                (UTType.jpeg, "image/jpeg", 0.60)] {
        let buffer = NSMutableData()
        guard let output = CGImageDestinationCreateWithData(buffer, type.identifier as CFString, 1, nil) else {
            continue
        }
        CGImageDestinationAddImage(output, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        if CGImageDestinationFinalize(output), buffer.length <= imageLimit {
            return Preview(mediaType: mime, data: buffer.base64EncodedString())
        }
    }
    throw Rejected.tooLarge
}

func run() throws -> Data {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard data.count <= inputLimit else { throw Rejected.tooLarge }
    guard CommandLine.arguments.count == 2, let limit = Int(CommandLine.arguments[1]), 1...8 ~= limit,
          let provider = CGDataProvider(data: data as CFData), let pdf = CGPDFDocument(provider),
          !pdf.isEncrypted, pdf.numberOfPages > 0 else { throw Rejected.invalid }
    if pdf.numberOfPages > limit { throw Rejected.tooLarge }
    if entryExists(pdf.catalog, "OCProperties") || entryExists(pdf.catalog, "AcroForm") {
        throw Rejected.layered
    }
    var viewer: CGPDFDictionaryRef?
    if let catalog = pdf.catalog, CGPDFDictionaryGetDictionary(catalog, "ViewerPreferences", &viewer),
       entryExists(viewer, "ViewArea") || entryExists(viewer, "ViewClip") {
        throw Rejected.layered
    }
    let previews: [Preview] = try (1...pdf.numberOfPages).map { index in
        guard let page = pdf.page(at: index) else { throw Rejected.invalid }
        return try autoreleasepool { try encode(raster(page)) }
    }
    return try JSONEncoder().encode(previews)
}

do {
    FileHandle.standardOutput.write(try run())
} catch Rejected.layered {
    exit(4)
} catch Rejected.tooLarge {
    exit(3)
} catch {
    exit(2)
}
