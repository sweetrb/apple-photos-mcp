import Foundation
import Photos
import UniformTypeIdentifiers

private struct ExportError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

private struct Response: Encodable {
    var status: String
    var files: [String: String] = [:]
    var errors: [String: String] = [:]
}

@main
struct PhotoKitExport {
    static func main() async {
        let args = CommandLine.arguments
        guard args.count >= 3 else { return }
        let result = URL(fileURLWithPath: args[2])
        let operation = args[1]
        // Each download invocation owns exactly one resource and one deadline.
        DispatchQueue.global().asyncAfter(deadline: .now() + (operation == "authorize" ? 180 : 65)) {
            try? write(Response(status: "timeout", errors: ["request": "PhotoKit timed out"]), to: result)
            exit(1)
        }

        var authorization = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        if operation == "authorize" && authorization == .notDetermined {
            authorization = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        }
        var response = Response(status: label(authorization))
        if operation == "download" && (authorization == .authorized || authorization == .limited) {
            do {
                guard args.count == 7, let uuid = UUID(uuidString: args[3]) else {
                    throw ExportError(message: "Expected a Photos asset UUID, destination, components and network flag.")
                }
                let directory = URL(fileURLWithPath: args[4], isDirectory: true)
                let component = args[5]
                response = try await download(
                    uuid: uuid, directory: directory, component: component,
                    networkAllowed: args[6] == "network", status: response.status
                )
            } catch {
                response.errors["request"] = error.localizedDescription
            }
        }
        try? write(response, to: result)
    }

    private static func write(_ response: Response, to result: URL) throws {
        try JSONEncoder().encode(response).write(to: result, options: .atomic)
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
        uuid: UUID, directory: URL, component: String, networkAllowed: Bool, status: String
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
        let output = directory.appendingPathComponent(name)
        do {
            try await PHAssetResourceManager.default().writeData(for: resource, toFile: output, options: options)
        } catch {
            let details = error as NSError
            throw ExportError(message: "\(details.localizedDescription) (\(details.domain) \(details.code))")
        }
        return Response(status: status, files: [component: name])
    }
}
