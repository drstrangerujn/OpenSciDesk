import Cocoa
import Darwin
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var splashView: NSView!
    private var statusLabel: NSTextField!
    private var daemonProcess: Process?
    private var daemonPort: Int = 8760
    private var currentSignInURL: URL?
    private var isQuitting = false
    private var downloadDestinations: [ObjectIdentifier: URL] = [:]

    private lazy var resourcesURL: URL = {
        Bundle.main.resourceURL ?? Bundle.main.bundleURL.appendingPathComponent("Contents/Resources")
    }()
    private lazy var runtimePythonURL: URL = {
        resourcesURL.appendingPathComponent("runtime/bin/python3")
    }()
    private lazy var srcURL: URL = {
        resourcesURL.appendingPathComponent("src")
    }()
    private lazy var dataDirURL: URL = {
        if let custom = ProcessInfo.processInfo.environment["OPENSCIDESK_DATA_DIR"] ?? ProcessInfo.processInfo.environment["OPENAI4S_DATA_DIR"], !custom.isEmpty {
            return URL(fileURLWithPath: (custom as NSString).expandingTildeInPath)
        }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".openscidesk")
    }()
    private lazy var logFileURL: URL = {
        dataDirURL.appendingPathComponent("logs/app.out")
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenus()
        setupWindow()
        bootWorkbench()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            window.makeKeyAndOrderFront(nil)
        }
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        isQuitting = true
        stopManagedDaemon()
    }

    private func setupMenus() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu()
        appMenuItem.submenu = appMenu
        appMenu.addItem(withTitle: "关于 OpenSciDesk", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "在默认浏览器中打开", action: #selector(openInDefaultBrowser), keyEquivalent: "b")
        appMenu.addItem(withTitle: "打开数据目录 (~/.openscidesk)", action: #selector(openDataDirectory), keyEquivalent: "")
        appMenu.addItem(withTitle: "查看运行日志", action: #selector(openLogFile), keyEquivalent: "l")
        appMenu.addItem(withTitle: "重启本地服务", action: #selector(restartDaemonAction), keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "退出 OpenSciDesk", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)
        let editMenu = NSMenu(title: "编辑")
        editMenuItem.submenu = editMenu
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")

        let viewMenuItem = NSMenuItem()
        mainMenu.addItem(viewMenuItem)
        let viewMenu = NSMenu(title: "视图")
        viewMenuItem.submenu = viewMenu
        viewMenu.addItem(withTitle: "刷新页面", action: #selector(reloadWebView), keyEquivalent: "r")
        viewMenu.addItem(withTitle: "放大", action: #selector(zoomIn), keyEquivalent: "+")
        viewMenu.addItem(withTitle: "缩小", action: #selector(zoomOut), keyEquivalent: "-")
        viewMenu.addItem(withTitle: "实际大小", action: #selector(zoomReset), keyEquivalent: "0")

        let windowMenuItem = NSMenuItem()
        mainMenu.addItem(windowMenuItem)
        let windowMenu = NSMenu(title: "窗口")
        windowMenuItem.submenu = windowMenu
        windowMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.windowsMenu = windowMenu

        NSApp.mainMenu = mainMenu
    }

    private func setupWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1360, height: 880)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "OpenSciDesk"
        window.minSize = NSSize(width: 960, height: 640)
        window.center()
        window.setFrameAutosaveName("OpenSciDeskMainWindow")
        window.delegate = self

        let container = NSView(frame: rect)
        container.autoresizingMask = [.width, .height]

        let webConfig = WKWebViewConfiguration()
        webConfig.preferences.javaScriptCanOpenWindowsAutomatically = true
        webConfig.websiteDataStore = .default()
        webView = WKWebView(frame: container.bounds, configuration: webConfig)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.isHidden = true
        container.addSubview(webView)

        splashView = NSView(frame: container.bounds)
        splashView.autoresizingMask = [.width, .height]
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 14
        stack.translatesAutoresizingMaskIntoConstraints = false

        let titleLabel = NSTextField(labelWithString: "OpenSciDesk")
        titleLabel.font = NSFont.systemFont(ofSize: 26, weight: .semibold)
        statusLabel = NSTextField(labelWithString: "正在启动本地科研工作台与安全沙箱…")
        statusLabel.font = NSFont.systemFont(ofSize: 13)
        statusLabel.textColor = .secondaryLabelColor
        let spinner = NSProgressIndicator()
        spinner.style = .spinning
        spinner.controlSize = .regular
        spinner.startAnimation(nil)

        stack.addArrangedSubview(titleLabel)
        stack.addArrangedSubview(spinner)
        stack.addArrangedSubview(statusLabel)
        splashView.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: splashView.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: splashView.centerYAnchor),
        ])
        container.addSubview(splashView)

        window.contentView = container
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func buildEnvironment(port: Int) -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        let dataPath = dataDirURL.path
        let runtimeBin = resourcesURL.appendingPathComponent("runtime/bin").path
        let basePath = env["PATH"] ?? ""
        env["PATH"] = "\(runtimeBin):/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin" + (basePath.isEmpty ? "" : ":\(basePath)")
        let existingPyPath = env["PYTHONPATH"] ?? ""
        env["PYTHONPATH"] = srcURL.path + (existingPyPath.isEmpty ? "" : ":\(existingPyPath)")
        env["OPENAI4S_DATA_DIR"] = dataPath
        env["OPENSCIDESK_DATA_DIR"] = dataPath
        env["OPENAI4S_HOST"] = "127.0.0.1"
        env["OPENAI4S_PORT"] = String(port)
        env["OPENAI4S_KERNEL_SANDBOX"] = env["OPENAI4S_KERNEL_SANDBOX"] ?? "enforce"
        env["PYTHONUSERBASE"] = dataDirURL.appendingPathComponent("pysite").path
        env["MPLBACKEND"] = "Agg"
        return env
    }

    private func runCLI(_ args: [String], env: [String: String]) -> (status: Int32, output: String) {
        let proc = Process()
        proc.executableURL = runtimePythonURL
        proc.arguments = ["-P", "-m", "openscidesk"] + args
        proc.environment = env
        proc.currentDirectoryURL = dataDirURL
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        do {
            try proc.run()
            proc.waitUntilExit()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let text = String(data: data, encoding: .utf8) ?? ""
            return (proc.terminationStatus, text.trimmingCharacters(in: .whitespacesAndNewlines))
        } catch {
            return (1, error.localizedDescription)
        }
    }

    private func isPortAvailable(_ port: UInt16) -> Bool {
        let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        if fd < 0 { return false }
        defer { Darwin.close(fd) }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = port.bigEndian
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let res = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return res == 0
    }

    private func allocateLoopbackPort(preferred: Int = 8760) -> Int {
        if let port16 = UInt16(exactly: preferred), isPortAvailable(port16) {
            return preferred
        }
        let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        if fd < 0 { return preferred }
        defer { Darwin.close(fd) }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = 0
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let bound = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bound == 0 else { return preferred }
        var boundAddr = sockaddr_in()
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        let got = withUnsafeMutablePointer(to: &boundAddr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.getsockname(fd, $0, &len)
            }
        }
        if got == 0 {
            return Int(UInt16(bigEndian: boundAddr.sin_port))
        }
        return preferred
    }

    private func probeHealth(port: Int) -> Bool {
        guard let url = URL(string: "http://127.0.0.1:\(port)/health") else { return false }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 1.0)
        request.httpMethod = "GET"
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        let session = URLSession(configuration: config)
        let semaphore = DispatchSemaphore(value: 0)
        var ok = false
        session.dataTask(with: request) { _, response, _ in
            if let http = response as? HTTPURLResponse, http.statusCode == 200 {
                ok = true
            }
            semaphore.signal()
        }.resume()
        session.finishTasksAndInvalidate()
        _ = semaphore.wait(timeout: .now() + 1.2)
        return ok
    }

    private func bootWorkbench() {
        splashView.isHidden = false
        webView.isHidden = true
        statusLabel.stringValue = "正在启动本地科研工作台与安全沙箱…"

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            do {
                try FileManager.default.createDirectory(
                    at: self.logFileURL.deletingLastPathComponent(),
                    withIntermediateDirectories: true
                )
            } catch {
                self.showStartupFailure("无法创建数据目录：\(error.localizedDescription)")
                return
            }

            let initialEnv = self.buildEnvironment(port: 8760)
            let existingStatus = self.runCLI(["status"], env: initialEnv)
            if existingStatus.status == 0 {
                let existingURL = self.runCLI(["url"], env: initialEnv)
                if existingURL.status == 0,
                   let lastLine = existingURL.output.split(separator: "\n").last.map(String.init),
                   let parsed = URL(string: lastLine) {
                    self.daemonPort = parsed.port ?? 8760
                    self.openLoadedURL(parsed)
                    return
                }
            }

            let preferredPort = Int(ProcessInfo.processInfo.environment["OPENAI4S_PORT"] ?? "8760") ?? 8760
            let chosenPort = self.allocateLoopbackPort(preferred: preferredPort)
            self.daemonPort = chosenPort
            let serveEnv = self.buildEnvironment(port: chosenPort)

            FileManager.default.createFile(atPath: self.logFileURL.path, contents: nil)
            guard let logHandle = try? FileHandle(forWritingTo: self.logFileURL) else {
                self.showStartupFailure("无法打开日志文件：\(self.logFileURL.path)")
                return
            }
            logHandle.seekToEndOfFile()

            let proc = Process()
            proc.executableURL = self.runtimePythonURL
            proc.arguments = [
                "-u", "-P", "-m", "openscidesk", "serve",
                "--no-browser", "--host", "127.0.0.1", "--port", String(chosenPort),
            ]
            proc.environment = serveEnv
            proc.currentDirectoryURL = self.dataDirURL
            proc.standardOutput = logHandle
            proc.standardError = logHandle

            do {
                try proc.run()
            } catch {
                self.showStartupFailure("无法启动内置 Python 服务：\(error.localizedDescription)")
                return
            }
            self.daemonProcess = proc

            let deadline = Date().addingTimeInterval(35.0)
            while Date() < deadline {
                if self.isQuitting { return }
                if !proc.isRunning {
                    self.showStartupFailure("本地服务意外退出（退出码 \(proc.terminationStatus)）。请查看日志了解详情。")
                    return
                }
                if self.probeHealth(port: chosenPort) {
                    let urlRes = self.runCLI(["url"], env: serveEnv)
                    if urlRes.status == 0,
                       let lastLine = urlRes.output.split(separator: "\n").last.map(String.init),
                       let parsed = URL(string: lastLine) {
                        self.openLoadedURL(parsed)
                        return
                    }
                    if let fallback = URL(string: "http://127.0.0.1:\(chosenPort)/") {
                        self.openLoadedURL(fallback)
                        return
                    }
                }
                Thread.sleep(forTimeInterval: 0.25)
            }

            self.showStartupFailure("等待本地服务就绪超时。请打开日志检查错误原因。")
        }
    }

    private func openLoadedURL(_ url: URL) {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.currentSignInURL = url
            self.webView.load(URLRequest(url: url))
        }
    }

    private func showStartupFailure(_ message: String) {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.statusLabel.stringValue = message
            let alert = NSAlert()
            alert.alertStyle = .critical
            alert.messageText = "OpenSciDesk 无法启动"
            alert.informativeText = message
            alert.addButton(withTitle: "查看日志")
            alert.addButton(withTitle: "重试")
            alert.addButton(withTitle: "退出")
            let response = alert.runModal()
            if response == .alertFirstButtonReturn {
                self.openLogFile()
            } else if response == .alertSecondButtonReturn {
                self.stopManagedDaemon()
                self.bootWorkbench()
            } else {
                NSApp.terminate(nil)
            }
        }
    }

    private func stopManagedDaemon() {
        guard let proc = daemonProcess else { return }
        if proc.isRunning {
            proc.terminate()
            let deadline = Date().addingTimeInterval(3.0)
            while proc.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.1)
            }
            if proc.isRunning {
                kill(proc.processIdentifier, SIGKILL)
            }
        }
        daemonProcess = nil
    }

    private func isAppServerURL(_ url: URL) -> Bool {
        guard let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https" else {
            return false
        }
        let host = (url.host ?? "").lowercased()
        let isLoopback = host == "127.0.0.1" || host == "localhost" || host == "::1"
        if !isLoopback { return false }
        let port = url.port ?? (scheme == "https" ? 443 : 80)
        return port == daemonPort
    }

    // MARK: - Menu Actions

    @objc private func openInDefaultBrowser() {
        let target = currentSignInURL ?? webView.url ?? URL(string: "http://127.0.0.1:\(daemonPort)/")
        if let url = target {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openDataDirectory() {
        try? FileManager.default.createDirectory(at: dataDirURL, withIntermediateDirectories: true)
        NSWorkspace.shared.open(dataDirURL)
    }

    @objc private func openLogFile() {
        if FileManager.default.fileExists(atPath: logFileURL.path) {
            NSWorkspace.shared.open(logFileURL)
        } else {
            openDataDirectory()
        }
    }

    @objc private func restartDaemonAction() {
        stopManagedDaemon()
        bootWorkbench()
    }

    @objc private func reloadWebView() {
        webView.reload()
    }

    @objc private func zoomIn() {
        webView.pageZoom = min(2.0, webView.pageZoom + 0.1)
    }

    @objc private func zoomOut() {
        webView.pageZoom = max(0.6, webView.pageZoom - 0.1)
    }

    @objc private func zoomReset() {
        webView.pageZoom = 1.0
    }

    // MARK: - WKNavigationDelegate

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        splashView.isHidden = true
        webView.isHidden = false
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        let scheme = url.scheme?.lowercased() ?? ""
        if scheme == "about" || scheme == "blob" || scheme == "data" {
            decisionHandler(.allow)
            return
        }
        if !isAppServerURL(url) {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        if navigationAction.targetFrame == nil {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse, decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        if let http = navigationResponse.response as? HTTPURLResponse,
           let disposition = http.value(forHTTPHeaderField: "Content-Disposition")?.lowercased(),
           disposition.contains("attachment") {
            decisionHandler(.download)
            return
        }
        if !navigationResponse.canShowMIMEType {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    // MARK: - WKUIDelegate

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url {
            let scheme = url.scheme?.lowercased() ?? ""
            if scheme == "http" || scheme == "https" {
                NSWorkspace.shared.open(url)
            }
        }
        return nil
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = true
        panel.beginSheetModal(for: window) { result in
            completionHandler(result == .OK ? panel.urls : nil)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "OpenSciDesk"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "OpenSciDesk"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { resp in
            completionHandler(resp == .alertFirstButtonReturn)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = "OpenSciDesk"
        alert.informativeText = prompt
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        alert.beginSheetModal(for: window) { resp in
            completionHandler(resp == .alertFirstButtonReturn ? field.stringValue : nil)
        }
    }

    // MARK: - WKDownloadDelegate

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let downloadsDir = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Downloads")
        let safeName = suggestedFilename.isEmpty ? "openscidesk-download" : URL(fileURLWithPath: suggestedFilename).lastPathComponent
        var candidate = downloadsDir.appendingPathComponent(safeName)
        let stem = candidate.deletingPathExtension().lastPathComponent
        let ext = candidate.pathExtension
        var counter = 1
        while FileManager.default.fileExists(atPath: candidate.path) {
            let renamed = ext.isEmpty ? "\(stem)-\(counter)" : "\(stem)-\(counter).\(ext)"
            candidate = downloadsDir.appendingPathComponent(renamed)
            counter += 1
        }
        downloadDestinations[ObjectIdentifier(download)] = candidate
        completionHandler(candidate)
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let dest = downloadDestinations.removeValue(forKey: ObjectIdentifier(download)) {
            NSWorkspace.shared.activateFileViewerSelecting([dest])
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        downloadDestinations.removeValue(forKey: ObjectIdentifier(download))
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.setActivationPolicy(.regular)
app.delegate = delegate
app.run()
