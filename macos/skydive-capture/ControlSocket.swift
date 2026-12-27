import Darwin
import Foundation

/// Newline-delimited JSON control server over `<control_dir>/ctl.sock` (mode 0600).
/// All accept, read, and callback handling runs strictly on the caller's serial queue.
final class ControlSocket {
    typealias CommandHandler = (String, [String: Any], @escaping ([String: Any]) -> Void) -> Void

    let socketPath: String
    private let queue: DispatchQueue
    private let handler: CommandHandler
    private var listenFD: Int32 = -1
    private var acceptSource: DispatchSourceRead?
    private var clients: [Int32: Client] = [:]
    private var closed = false

    private final class Client {
        let fd: Int32
        let source: DispatchSourceRead
        var buffer = Data()
        var eofSeen = false
        var awaitingResponse = false
        var closed = false

        init(fd: Int32, source: DispatchSourceRead) {
            self.fd = fd
            self.source = source
        }
    }

    init(controlDir: URL, queue: DispatchQueue, handler: @escaping CommandHandler) throws {
        self.queue = queue
        self.handler = handler

        try FileManager.default.createDirectory(
            at: controlDir,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        _ = chmod(controlDir.path, S_IRWXU)

        let path = controlDir.appendingPathComponent("ctl.sock").path
        self.socketPath = path

        var addr = sockaddr_un()
        let pathBytes = path.utf8CString
        let maxPathLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard pathBytes.count <= maxPathLen else {
            throw CaptureError("Control socket path too long (\(pathBytes.count) > \(maxPathLen)): \(path)")
        }

        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw CaptureError("Cannot create control socket: errno=\(errno)")
        }

        do {
            try Self.configureFD(fd)
            unlink(path)

            addr.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
            addr.sun_family = sa_family_t(AF_UNIX)
            withUnsafeMutableBytes(of: &addr.sun_path) { raw in
                pathBytes.withUnsafeBytes { src in
                    raw.copyBytes(from: src)
                }
            }

            let bindResult = withUnsafePointer(to: &addr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                    Darwin.bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            guard bindResult == 0 else {
                throw CaptureError("Cannot bind control socket \(path): errno=\(errno)")
            }
            guard chmod(path, S_IRUSR | S_IWUSR) == 0 else {
                let err = errno
                unlink(path)
                throw CaptureError("Cannot chmod control socket \(path): errno=\(err)")
            }
            guard Darwin.listen(fd, 16) == 0 else {
                let err = errno
                unlink(path)
                throw CaptureError("Cannot listen on control socket \(path): errno=\(err)")
            }
            listenFD = fd
        } catch {
            Darwin.close(fd)
            throw error
        }

        let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
        source.setEventHandler { [weak self] in
            self?.acceptPending()
        }
        source.setCancelHandler {
            Darwin.close(fd)
        }
        acceptSource = source
        source.resume()
    }

    private static func configureFD(_ fd: Int32) throws {
        let flags = fcntl(fd, F_GETFL)
        guard flags >= 0, fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 else {
            throw CaptureError("Cannot set O_NONBLOCK on socket: errno=\(errno)")
        }
        let fdFlags = fcntl(fd, F_GETFD)
        guard fdFlags >= 0, fcntl(fd, F_SETFD, fdFlags | FD_CLOEXEC) == 0 else {
            throw CaptureError("Cannot set FD_CLOEXEC on socket: errno=\(errno)")
        }
        var one: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
    }

    private func acceptPending() {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !closed, listenFD >= 0 else { return }
        while true {
            let clientFD = Darwin.accept(listenFD, nil, nil)
            if clientFD < 0 {
                if errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR { return }
                report("Control socket accept error: errno=\(errno)")
                return
            }
            do {
                try Self.configureFD(clientFD)
            } catch {
                Darwin.close(clientFD)
                continue
            }
            let source = DispatchSource.makeReadSource(fileDescriptor: clientFD, queue: queue)
            let client = Client(fd: clientFD, source: source)
            clients[clientFD] = client
            source.setEventHandler { [weak self, weak client] in
                guard let self, let client else { return }
                self.readFromClient(client)
            }
            source.setCancelHandler {
                Darwin.close(clientFD)
            }
            source.resume()
        }
    }

    private func readFromClient(_ client: Client) {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !closed, !client.closed else { return }

        var chunk = [UInt8](repeating: 0, count: 4096)
        while true {
            let n = Darwin.read(client.fd, &chunk, chunk.count)
            if n > 0 {
                client.buffer.append(contentsOf: chunk[0..<n])
                if client.buffer.count > 65_536 {
                    sendJSON(["ok": false, "error": "Request too large"], to: client)
                    closeClient(client)
                    return
                }
            } else if n == 0 {
                client.eofSeen = true
                break
            } else {
                if errno == EINTR { continue }
                if errno == EAGAIN || errno == EWOULDBLOCK { break }
                closeClient(client)
                return
            }
        }
        processNextLine(for: client)
    }

    private func processNextLine(for client: Client) {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !closed, !client.closed, !client.awaitingResponse else { return }

        let lineData: Data
        if let nlIndex = client.buffer.firstIndex(of: 0x0A) {
            lineData = Data(client.buffer[..<nlIndex])
            client.buffer.removeSubrange(...nlIndex)
        } else if client.eofSeen {
            if client.buffer.isEmpty {
                closeClient(client)
                return
            }
            lineData = client.buffer
            client.buffer.removeAll(keepingCapacity: false)
        } else {
            return
        }

        let trimmed = String(data: lineData, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if trimmed.isEmpty {
            if client.eofSeen && client.buffer.isEmpty {
                closeClient(client)
            } else {
                processNextLine(for: client)
            }
            return
        }

        guard let obj = try? JSONSerialization.jsonObject(with: Data(trimmed.utf8)),
              let dict = obj as? [String: Any],
              let cmd = dict["cmd"] as? String, !cmd.isEmpty else {
            guard sendJSON(["ok": false, "error": "Invalid JSON command"], to: client) else { return }
            if client.eofSeen && client.buffer.isEmpty {
                closeClient(client)
            } else {
                processNextLine(for: client)
            }
            return
        }

        client.awaitingResponse = true
        handler(cmd, dict) { [weak self, weak client] response in
            guard let self else { return }
            self.queue.async { [weak self, weak client] in
                guard let self, let client, !client.closed else { return }
                let sent = self.sendJSON(response, to: client)
                client.awaitingResponse = false
                guard sent else { return }
                if cmd == "shutdown" || (client.eofSeen && client.buffer.isEmpty) {
                    self.closeClient(client)
                } else {
                    self.processNextLine(for: client)
                }
            }
        }
    }

    @discardableResult
    private func sendJSON(_ object: [String: Any], to client: Client) -> Bool {
        guard !client.closed else { return false }
        guard var data = try? JSONSerialization.data(withJSONObject: object, options: []) else {
            closeClient(client)
            return false
        }
        data.append(0x0A)
        var completed = false
        data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var offset = 0
            let total = raw.count
            let deadline = Date().addingTimeInterval(0.1)
            while offset < total {
                let written = Darwin.write(client.fd, base.advanced(by: offset), total - offset)
                if written > 0 {
                    offset += written
                } else if written < 0 && errno == EINTR {
                    continue
                } else if written < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) {
                    if Date() >= deadline { break }
                    var pfd = pollfd(fd: client.fd, events: Int16(POLLOUT), revents: 0)
                    _ = Darwin.poll(&pfd, 1, 10)
                } else {
                    break
                }
            }
            completed = (offset == total)
        }
        if !completed {
            closeClient(client)
        }
        return completed
    }

    private func closeClient(_ client: Client) {
        guard !client.closed else { return }
        client.closed = true
        clients.removeValue(forKey: client.fd)
        client.source.cancel()
    }

    func close() {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !closed else { return }
        closed = true
        for client in clients.values {
            client.closed = true
            client.source.cancel()
        }
        clients.removeAll()
        acceptSource?.cancel()
        acceptSource = nil
        listenFD = -1
        unlink(socketPath)
    }
}
