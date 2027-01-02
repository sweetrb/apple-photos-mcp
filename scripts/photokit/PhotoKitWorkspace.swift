import Darwin
import Foundation

struct ExportError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

final class PhotoKitWorkspace: Sendable {
    private let descriptor: Int32

    init(path: String) throws {
        // Use the system's per-user temporary root, independently of TMPDIR.
        var buffer = [CChar](repeating: 0, count: Int(PATH_MAX))
        let count = confstr(_CS_DARWIN_USER_TEMP_DIR, &buffer, buffer.count)
        guard count > 0, count <= buffer.count else {
            throw ExportError(message: "The per-user temporary directory is unavailable.")
        }
        let temp = URL(fileURLWithPath: String(cString: buffer), isDirectory: true).standardizedFileURL
        let root = temp.deletingLastPathComponent().resolvingSymlinksInPath()
            .appendingPathComponent(temp.lastPathComponent, isDirectory: true)
        let requested = URL(fileURLWithPath: path, isDirectory: true).standardizedFileURL
        let resolved = requested.resolvingSymlinksInPath()
        let name = requested.lastPathComponent
        guard path.hasPrefix("/"),
              name.hasPrefix("apple-photos-photokit-"),
              resolved.deletingLastPathComponent().path == root.path,
              resolved.lastPathComponent == name else {
            throw ExportError(message: "Use a private PhotoKit workspace in the per-user temporary directory.")
        }

        let rootDescriptor = open(root.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard rootDescriptor >= 0 else { throw POSIXError(.EACCES) }
        defer { close(rootDescriptor) }
        // Use the canonical root and a single child component. Holding the
        // directory descriptor also confines writes if a path is renamed.
        let workspace = openat(rootDescriptor, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard workspace >= 0 else { throw POSIXError(.EACCES) }
        var attributes = stat()
        guard fstat(workspace, &attributes) == 0,
              attributes.st_uid == getuid(),
              attributes.st_mode & 0o777 == 0o700 else {
            close(workspace)
            throw ExportError(message: "The PhotoKit workspace must be owned by the current user and mode 0700.")
        }
        descriptor = workspace
    }

    deinit { close(descriptor) }

    func create(_ name: String) throws -> FileHandle {
        guard !name.isEmpty, name != ".", name != "..", !name.contains("/") else {
            throw ExportError(message: "Expected a filename inside the PhotoKit workspace.")
        }
        let output = openat(descriptor, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, mode_t(0o600))
        guard output >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        return FileHandle(fileDescriptor: output, closeOnDealloc: true)
    }
}
