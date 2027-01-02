import Foundation
import Photos
import UniformTypeIdentifiers

private struct Response: Encodable {
    var status: String
    var files: [String: String] = [:]
    var errors: [String: String] = [:]
}

@main
struct PhotoKitExport {
    static func main() async {
        let args = CommandLine.arguments
        guard args.count >= 3 else { exit(2) }
        let operation = args[1]
        guard (["authorize", "status"].contains(operation) && args.count == 3)
            || (operation == "download" && args.count == 7) else { exit(2) }
        guard let workspace = try? PhotoKitWorkspace(path: args[2]) else { exit(2) }

        var timeout = operation == "authorize" ? 180.0 : 6.0
        if operation == "download" {
            guard let limit = Double(args[6]), limit.isFinite, limit > 0, limit <= 65 else { exit(2) }
            timeout = limit
        }
        // The caller can shorten this resource's deadline near the batch limit.
        DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
            try? write(Response(status: "timeout", errors: ["request": "PhotoKit timed out"]), in: workspace)
            exit(1)
        }

        var authorization = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        if operation == "authorize" && authorization == .notDetermined {
            authorization = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        }
        var response = Response(status: label(authorization))
        if operation == "download" && (authorization == .authorized || authorization == .limited) {
            do {
                guard let uuid = UUID(uuidString: args[3]) else {
                    throw ExportError(message: "Expected a Photos asset UUID.")
                }
                response = try await download(
                    uuid: uuid, workspace: workspace, component: args[4],
                    networkAllowed: args[5] == "network", status: response.status
                )
            } catch {
                response.errors["request"] = error.localizedDescription
            }
        }
        try? write(response, in: workspace)
    }

    private static func write(_ response: Response, in workspace: PhotoKitWorkspace) throws {
        let file = try workspace.create("result.json")
        try file.write(contentsOf: JSONEncoder().encode(response))
        try file.close()
    }

    private static func label(_ status: PHAuthorizationStatus) -> String {
        switch status {
        case .authorized: return "authorized"
        case .limited: return "limited"
        case .notDetermined: return "not-determined"
        case .denied: return "denied"
        case .restricted: return "restricted"
        @unknown default: return "unknown"
        }
    }

    private static func sharedAsset(uuid: UUID) -> PHAsset? {
        let id = uuid.uuidString
        let options = PHFetchOptions()
        options.includeAssetSourceTypes = .typeCloudShared
        options.includeHiddenAssets = true
        let exact = PHAsset.fetchAssets(withLocalIdentifiers: [id + "/L0/001", id], options: options)
        if let asset = exact.firstObject, asset.sourceType.contains(.typeCloudShared) {
            return asset
        }

        // A Photos local identifier can have a different suffix across libraries.
        let albums = PHAssetCollection.fetchAssetCollections(with: .album, subtype: .albumCloudShared, options: nil)
        for i in 0..<albums.count {
            let assets = PHAsset.fetchAssets(in: albums.object(at: i), options: options)
            for j in 0..<assets.count {
                let asset = assets.object(at: j)
                if asset.localIdentifier.split(separator: "/").first?.uppercased() == id {
                    return asset
                }
            }
        }
        return nil
    }

    private static func download(
        uuid: UUID, workspace: PhotoKitWorkspace, component: String, networkAllowed: Bool, status: String
    ) async throws -> Response {
        let type: PHAssetResourceType
        switch component {
        case "motion": type = .pairedVideo
        case "still": type = .photo
        default: throw ExportError(message: "Expected a still or motion resource.")
        }
        guard let asset = sharedAsset(uuid: uuid) else {
            throw ExportError(message: "PhotoKit could not find the asset in iCloud Shared Albums.")
        }
        guard asset.mediaSubtypes.contains(.photoLive) else {
            throw ExportError(message: "PhotoKit does not expose this Shared Album asset as a Live Photo.")
        }
        let resources = PHAssetResource.assetResources(for: asset)
        guard let resource = resources.first(where: { $0.type == type }) else {
            throw ExportError(message: "PhotoKit did not return the original \(component) resource.")
        }
        let options = PHAssetResourceRequestOptions()
        options.isNetworkAccessAllowed = networkAllowed
        let typeExtension = UTType(resource.uniformTypeIdentifier)?.preferredFilenameExtension
        let name = component + "." + (typeExtension ?? (component == "motion" ? "mov" : "jpeg"))
        let output = try workspace.create(name)
        let writer = ResourceWriter(output)
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            PHAssetResourceManager.default().requestData(
                for: resource, options: options, dataReceivedHandler: { writer.append($0) }
            ) { error in
                if let failure = writer.finish(error) {
                    continuation.resume(throwing: failure)
                } else {
                    continuation.resume()
                }
            }
        }
        return Response(status: status, files: [component: name])
    }
}


// PhotoKit supplies chunks asynchronously. Write to an already-open,
// exclusive file instead of giving PhotoKit another path to resolve.
private final class ResourceWriter: @unchecked Sendable {
    private let file: FileHandle
    private let lock = NSLock()
    private var failure: Error?

    init(_ file: FileHandle) { self.file = file }

    func append(_ data: Data) {
        lock.lock()
        defer { lock.unlock() }
        guard failure == nil else { return }
        do {
            try file.write(contentsOf: data)
        } catch {
            failure = error
        }
    }

    func finish(_ requestError: Error?) -> Error? {
        lock.lock()
        defer { lock.unlock() }
        do {
            try file.close()
        } catch {
            return failure ?? requestError ?? error
        }
        return failure ?? requestError
    }
}
