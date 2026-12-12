using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.RegularExpressions;

namespace OpenSciDesk.Windows;

internal enum WslProbeKind
{
    Ready,
    NeedsRootfsImport,
    WslMissingOrDisabled,
    VirtualizationDisabled,
    Wsl1Only,
    Error,
}

internal sealed record WslDistroInfo(string Name, string State, int Version, bool IsDefault);

internal sealed record WslProbeResult(
    WslProbeKind Kind,
    string? Distro,
    bool HasExistingData,
    string Detail);

internal sealed record PackageFacts(
    string Version,
    string PayloadPath,
    string PayloadName,
    string PayloadDigest,
    string BundleDir,
    string? RootfsPath,
    string? RootfsDigest);

internal sealed class WslBackend
{
    private readonly string appDir;
    private readonly Action<string> log;

    public string BindHost { get; private set; }
    public string ClientHost { get; private set; }
    public int AppPort { get; }
    public string LocalDataRoot { get; }
    public string? LoadedUrl { get; private set; }
    public string? ActiveDistro { get; private set; }

    private string? activeBundleDir;
    private string? activeBootstrapLinux;

    public WslBackend(string appDir, Action<string> log)
    {
        this.appDir = appDir;
        this.log = log;

        var localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        LocalDataRoot = Path.Combine(localAppData, "OpenSciDesk");

        var rawHost = EnvFirst("OPENSCIDESK_HOST", "OPENAI4S_HOST") ?? "127.0.0.1";
        BindHost = rawHost;
        ClientHost = rawHost switch
        {
            "0.0.0.0" => "127.0.0.1",
            "::" => "::1",
            _ => rawHost,
        };

        var portRaw = EnvFirst("OPENSCIDESK_PORT", "OPENAI4S_PORT") ?? "8760";
        AppPort = int.TryParse(portRaw, out var parsed) && parsed >= 1 && parsed <= 65535 ? parsed : 8760;
    }

    public static string? EnvFirst(params string[] names)
    {
        foreach (var name in names)
        {
            var value = Environment.GetEnvironmentVariable(name);
            if (!string.IsNullOrWhiteSpace(value)) return value.Trim();
        }
        return null;
    }

    public static string GetWslExecutable()
    {
        var sysWsl = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "wsl.exe");
        return File.Exists(sysWsl) ? sysWsl : "wsl.exe";
    }

    public static string CleanWslOutput(byte[] bytes)
    {
        if (bytes.Length == 0) return string.Empty;
        // Older Windows 10 builds emit UTF-16LE when WSL_UTF8 is ignored.
        var zeroCount = 0;
        var oddZeros = 0;
        for (var i = 0; i < bytes.Length; i++)
        {
            if (bytes[i] == 0)
            {
                zeroCount++;
                if (i % 2 == 1) oddZeros++;
            }
        }
        string raw;
        if (bytes.Length >= 2 && bytes[0] == 0xFF && bytes[1] == 0xFE)
        {
            raw = Encoding.Unicode.GetString(bytes, 2, bytes.Length - 2);
        }
        else if (zeroCount > bytes.Length / 5 && oddZeros >= zeroCount * 3 / 4 && bytes.Length % 2 == 0)
        {
            raw = Encoding.Unicode.GetString(bytes);
        }
        else
        {
            raw = Encoding.UTF8.GetString(bytes);
        }
        return raw.Replace("\0", string.Empty);
    }

    private static async Task<(int ExitCode, string Stdout, string Stderr)> RunProcessCaptureAsync(
        string fileName,
        IReadOnlyList<string> args,
        IDictionary<string, string>? extraEnv = null,
        CancellationToken cancellationToken = default)
    {
        var psi = new ProcessStartInfo
        {
            FileName = fileName,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        psi.Environment["WSL_UTF8"] = "1";
        if (extraEnv != null)
        {
            foreach (var kv in extraEnv)
            {
                psi.Environment[kv.Key] = kv.Value;
            }
        }
        foreach (var arg in args)
        {
            psi.ArgumentList.Add(arg);
        }

        using var proc = new Process { StartInfo = psi };
        proc.Start();

        await using var msOut = new MemoryStream();
        await using var msErr = new MemoryStream();
        var readOut = proc.StandardOutput.BaseStream.CopyToAsync(msOut, cancellationToken);
        var readErr = proc.StandardError.BaseStream.CopyToAsync(msErr, cancellationToken);
        await proc.WaitForExitAsync(cancellationToken);
        await Task.WhenAll(readOut, readErr);

        return (proc.ExitCode, CleanWslOutput(msOut.ToArray()), CleanWslOutput(msErr.ToArray()));
    }

    public PackageFacts ReadPackageFacts()
    {
        var versionFile = Path.Combine(appDir, "VERSION");
        if (!File.Exists(versionFile))
        {
            throw new InvalidOperationException("安装包缺少 VERSION 文件，请重新安装 OpenSciDesk。");
        }
        var version = File.ReadAllText(versionFile).Trim();

        var payloadDir = Path.Combine(appDir, "payload");
        var payload = Directory.Exists(payloadDir)
            ? Directory.EnumerateFiles(payloadDir, "*.tar.gz").FirstOrDefault()
            : null;
        if (payload == null)
        {
            throw new InvalidOperationException("安装包缺少 OpenSciDesk Linux 运行包（payload/*.tar.gz），请重新安装。");
        }
        var digestFile = payload + ".sha256";
        if (!File.Exists(digestFile))
        {
            throw new InvalidOperationException("安装包缺少 payload SHA-256 校验文件，请重新安装。");
        }
        var payloadDigest = File.ReadAllText(digestFile).Trim().Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries)[0];
        var payloadName = Path.GetFileName(payload);
        var bundleDir = Regex.Replace(payloadName, @"\.tar\.gz$", string.Empty);

        var rootfsPath = Path.Combine(appDir, "wsl", "openscidesk-wsl-rootfs-x86_64.tar.gz");
        string? rootfsDigest = null;
        if (File.Exists(rootfsPath))
        {
            var rootfsSha = rootfsPath + ".sha256";
            if (File.Exists(rootfsSha))
            {
                rootfsDigest = File.ReadAllText(rootfsSha).Trim().Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries)[0];
            }
        }
        else
        {
            rootfsPath = null;
        }

        return new PackageFacts(version, payload, payloadName, payloadDigest, bundleDir, rootfsPath, rootfsDigest);
    }

    public static List<WslDistroInfo> ParseDistros(string listingOutput)
    {
        var distros = new List<WslDistroInfo>();
        foreach (var rawLine in listingOutput.Split(['\r', '\n'], StringSplitOptions.RemoveEmptyEntries))
        {
            var text = rawLine.Trim();
            if (string.IsNullOrEmpty(text)) continue;
            var isDefault = text.StartsWith('*');
            text = text.TrimStart('*').Trim();
            var padded = true;
            var fields = Regex.Split(text, @"\s{2,}");
            if (fields.Length < 3)
            {
                padded = false;
                fields = Regex.Split(text, @"\s+");
            }
            if (fields.Length < 3) continue;
            if (!int.TryParse(fields[^1], out var wslVer)) continue;
            var state = fields[^2];
            var name = padded
                ? string.Join(" ", fields[..^2])
                : fields[0];
            distros.Add(new WslDistroInfo(name, state, wslVer, isDefault));
        }
        return distros;
    }

    public async Task<WslProbeResult> ProbeWslStatusAsync(CancellationToken cancellationToken = default)
    {
        var wslExe = GetWslExecutable();
        try
        {
            var check = await RunProcessCaptureAsync(wslExe, ["--status"], cancellationToken: cancellationToken);
            var combined = (check.Stdout + "\n" + check.Stderr).Trim();
            if (combined.Contains("HCS_E_HYPERV_NOT_INSTALLED", StringComparison.OrdinalIgnoreCase) ||
                combined.Contains("0x80370102", StringComparison.OrdinalIgnoreCase) ||
                combined.Contains("Enable the Virtual Machine Platform", StringComparison.OrdinalIgnoreCase) ||
                combined.Contains("请启用虚拟机平台", StringComparison.OrdinalIgnoreCase) ||
                combined.Contains("BIOS", StringComparison.OrdinalIgnoreCase))
            {
                if (combined.Contains("BIOS", StringComparison.OrdinalIgnoreCase) ||
                    combined.Contains("0x80370102", StringComparison.OrdinalIgnoreCase))
                {
                    return new WslProbeResult(WslProbeKind.VirtualizationDisabled, null, false, combined);
                }
                return new WslProbeResult(WslProbeKind.WslMissingOrDisabled, null, false, combined);
            }
        }
        catch (Exception ex)
        {
            return new WslProbeResult(WslProbeKind.WslMissingOrDisabled, null, false, ex.Message);
        }

        try
        {
            var listing = await RunProcessCaptureAsync(wslExe, ["--list", "--verbose"], cancellationToken: cancellationToken);
            var combined = (listing.Stdout + "\n" + listing.Stderr).Trim();
            if (listing.ExitCode != 0)
            {
                if (combined.Contains("0x800701bc", StringComparison.OrdinalIgnoreCase) ||
                    combined.Contains("Virtual Machine Platform", StringComparison.OrdinalIgnoreCase) ||
                    combined.Contains("WSL 2", StringComparison.OrdinalIgnoreCase) && combined.Contains("update", StringComparison.OrdinalIgnoreCase))
                {
                    return new WslProbeResult(WslProbeKind.WslMissingOrDisabled, null, false, combined);
                }
                return new WslProbeResult(WslProbeKind.NeedsRootfsImport, null, false, combined);
            }

            var distros = ParseDistros(listing.Stdout)
                .Where(d => !Regex.IsMatch(d.Name, @"^(docker-desktop|rancher-desktop|podman-machine)(-|$)"))
                .ToList();

            var overrideDistro = EnvFirst("OPENSCIDESK_WSL_DISTRO", "OPENAI4S_WSL_DISTRO");
            if (!string.IsNullOrEmpty(overrideDistro))
            {
                var found = distros.FirstOrDefault(d => string.Equals(d.Name, overrideDistro, StringComparison.Ordinal));
                if (found == null)
                {
                    return new WslProbeResult(WslProbeKind.Error, null, false, $"指定的 WSL 发行版 '{overrideDistro}' 未安装。");
                }
                if (found.Version != 2)
                {
                    return new WslProbeResult(WslProbeKind.Wsl1Only, found.Name, false, $"'{found.Name}' 当前为 WSL 1。");
                }
                var hasData = await CheckDistroHasInstallAsync(wslExe, found.Name, cancellationToken);
                return new WslProbeResult(WslProbeKind.Ready, found.Name, hasData, "ok");
            }

            var wsl2 = distros.Where(d => d.Version == 2).ToList();
            if (wsl2.Count == 0)
            {
                if (distros.Count > 0)
                {
                    return new WslProbeResult(WslProbeKind.Wsl1Only, distros[0].Name, false, $"现有发行版 '{distros[0].Name}' 为 WSL 1。");
                }
                return new WslProbeResult(WslProbeKind.NeedsRootfsImport, null, false, "no wsl2 distro yet");
            }

            var dedicated = wsl2.FirstOrDefault(d => string.Equals(d.Name, "OpenSciDesk", StringComparison.Ordinal));
            if (dedicated != null)
            {
                var hasData = await CheckDistroHasInstallAsync(wslExe, dedicated.Name, cancellationToken);
                return new WslProbeResult(WslProbeKind.Ready, dedicated.Name, hasData, "dedicated");
            }

            foreach (var d in wsl2)
            {
                if (await CheckDistroHasInstallAsync(wslExe, d.Name, cancellationToken))
                {
                    return new WslProbeResult(WslProbeKind.Ready, d.Name, true, "existing-data");
                }
            }

            return new WslProbeResult(WslProbeKind.NeedsRootfsImport, null, false, "will import dedicated rootfs");
        }
        catch (Exception ex)
        {
            return new WslProbeResult(WslProbeKind.WslMissingOrDisabled, null, false, ex.Message);
        }
    }

    private async Task<bool> CheckDistroHasInstallAsync(string wslExe, string distro, CancellationToken ct)
    {
        var wslDataDir = EnvFirst("OPENSCIDESK_WSL_DATA_DIR", "OPENAI4S_WSL_DATA_DIR");
        var script = string.IsNullOrEmpty(wslDataDir)
            ? "test -d \"$HOME/.openscidesk/app\""
            : $"test -d \"{wslDataDir}/app\"";
        var res = await RunProcessCaptureAsync(wslExe, ["-d", distro, "--exec", "sh", "-c", script], cancellationToken: ct);
        return res.ExitCode == 0;
    }

    public static bool EnableWsl2Elevated()
    {
        try
        {
            var psi = new ProcessStartInfo
            {
                FileName = GetWslExecutable(),
                Arguments = "--install --no-distribution",
                UseShellExecute = true,
                Verb = "runas",
            };
            using var proc = Process.Start(psi);
            if (proc == null) return false;
            proc.WaitForExit();
            return true;
        }
        catch
        {
            return false;
        }
    }

    private async Task<string> EnsureDedicatedDistroAsync(PackageFacts facts, Action<string, int> report, CancellationToken ct)
    {
        if (string.IsNullOrEmpty(facts.RootfsPath))
        {
            throw new InvalidOperationException("未找到内置 WSL2 运行环境镜像（openscidesk-wsl-rootfs-x86_64.tar.gz），也未检测到可用 WSL2 Ubuntu 24.04。");
        }

        report("正在初始化本地安全沙箱（首次导入，约 10-20 秒）…", 15);
        var wslStore = Path.Combine(LocalDataRoot, "wsl");
        Directory.CreateDirectory(wslStore);

        var wslExe = GetWslExecutable();
        var importRes = await RunProcessCaptureAsync(
            wslExe,
            ["--import", "OpenSciDesk", wslStore, facts.RootfsPath, "--version", "2"],
            cancellationToken: ct);

        if (importRes.ExitCode != 0)
        {
            var msg = (importRes.Stdout + "\n" + importRes.Stderr).Trim();
            log($"wsl --import failed ({importRes.ExitCode}): {msg}");
            if (msg.Contains("0x80370102", StringComparison.OrdinalIgnoreCase) ||
                msg.Contains("BIOS", StringComparison.OrdinalIgnoreCase))
            {
                throw new WslSetupRequiredException(WslProbeKind.VirtualizationDisabled, msg);
            }
            if (msg.Contains("Virtual Machine Platform", StringComparison.OrdinalIgnoreCase) ||
                msg.Contains("HCS_E_", StringComparison.OrdinalIgnoreCase) ||
                msg.Contains("0x800701bc", StringComparison.OrdinalIgnoreCase) ||
                msg.Contains("WSL 2", StringComparison.OrdinalIgnoreCase))
            {
                throw new WslSetupRequiredException(WslProbeKind.WslMissingOrDisabled, msg);
            }
            throw new InvalidOperationException("导入 OpenSciDesk 运行环境失败：" + msg);
        }

        log("Dedicated WSL2 distro 'OpenSciDesk' imported successfully.");
        return "OpenSciDesk";
    }

    private static bool IsLocalhostForwardingDisabled()
    {
        var wslCfg = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".wslconfig");
        if (!File.Exists(wslCfg)) return false;
        var section = string.Empty;
        var disabled = false;
        var mirrored = false;
        foreach (var raw in File.ReadLines(wslCfg))
        {
            var line = raw.Trim();
            var sec = Regex.Match(line, @"^\[([^]]+)\]$");
            if (sec.Success)
            {
                section = sec.Groups[1].Value.Trim().ToLowerInvariant();
                continue;
            }
            if (section != "wsl2" || string.IsNullOrEmpty(line) || line.StartsWith('#')) continue;
            var lhf = Regex.Match(line, @"^localhostForwarding\s*=\s*([^#;]+)");
            if (lhf.Success)
            {
                var val = lhf.Groups[1].Value.Trim().ToLowerInvariant();
                disabled = val is "false" or "0" or "no" or "off";
            }
            var netMode = Regex.Match(line, @"^networkingMode\s*=\s*([^#;]+)");
            if (netMode.Success)
            {
                mirrored = netMode.Groups[1].Value.Trim().ToLowerInvariant() == "mirrored";
            }
        }
        return disabled && !mirrored;
    }

    private async Task<string?> GetWslIpv4Async(string wslExe, string distro, CancellationToken ct)
    {
        var res = await RunProcessCaptureAsync(wslExe, ["-d", distro, "--exec", "ip", "-4", "-o", "addr", "show", "dev", "eth0", "scope", "global"], cancellationToken: ct);
        var ip = ExtractFirstNonLoopbackIpv4(res.Stdout);
        if (ip != null) return ip;

        res = await RunProcessCaptureAsync(wslExe, ["-d", distro, "--exec", "hostname", "-I"], cancellationToken: ct);
        return ExtractFirstNonLoopbackIpv4(res.Stdout);
    }

    private static string? ExtractFirstNonLoopbackIpv4(string output)
    {
        foreach (Match m in Regex.Matches(output, @"\b(?:\d{1,3}\.){3}\d{1,3}\b"))
        {
            if (IPAddress.TryParse(m.Value, out var addr) &&
                addr.AddressFamily == AddressFamily.InterNetwork &&
                !IPAddress.IsLoopback(addr))
            {
                return addr.ToString();
            }
        }
        return null;
    }

    private List<string> BuildBootstrapArgs(string distro, string bootstrapLinux, IReadOnlyList<string> args, string? user = null)
    {
        var wslProxy = EnvFirst("OPENSCIDESK_WSL_PROXY", "OPENAI4S_WSL_PROXY");
        var wslDataDir = EnvFirst("OPENSCIDESK_WSL_DATA_DIR", "OPENAI4S_WSL_DATA_DIR");
        var fakeIpMode = (EnvFirst("OPENSCIDESK_WSL_FAKE_IP_DNS", "OPENAI4S_WSL_FAKE_IP_DNS") ?? "auto").ToLowerInvariant();
        var pypiIndex = EnvFirst("OPENSCIDESK_WSL_PYPI_INDEX", "OPENAI4S_WSL_PYPI_INDEX") ?? "https://pypi.tuna.tsinghua.edu.cn/simple";
        var condaMirror = EnvFirst("OPENSCIDESK_WSL_CONDA_MIRROR", "OPENAI4S_WSL_CONDA_MIRROR") ?? "https://mirrors.tuna.tsinghua.edu.cn/anaconda";

        var list = new List<string> { "-d", distro };
        if (!string.IsNullOrEmpty(user))
        {
            list.Add("-u");
            list.Add(user);
        }
        list.Add("--exec");
        list.Add("env");
        list.Add($"OPENAI4S_HOST={BindHost}");
        list.Add($"OPENAI4S_PORT={AppPort}");
        if (!string.IsNullOrEmpty(wslDataDir))
        {
            list.Add($"OPENAI4S_DATA_DIR={wslDataDir}");
            list.Add($"OPENSCIDESK_DATA_DIR={wslDataDir}");
        }
        list.Add($"OPENAI4S_FAKE_IP_DNS_MODE={fakeIpMode}");
        if (string.Equals(pypiIndex, "off", StringComparison.OrdinalIgnoreCase))
        {
            list.Add("OPENAI4S_PYPI_INDEX_URL=off");
            list.Add("PIP_INDEX_URL=");
            list.Add("UV_DEFAULT_INDEX=");
        }
        else
        {
            list.Add($"OPENAI4S_PYPI_INDEX_URL={pypiIndex}");
            list.Add($"PIP_INDEX_URL={pypiIndex}");
            list.Add($"UV_DEFAULT_INDEX={pypiIndex}");
        }
        if (string.Equals(condaMirror, "off", StringComparison.OrdinalIgnoreCase))
        {
            list.Add("OPENAI4S_CONDA_MIRROR=off");
        }
        else
        {
            list.Add($"OPENAI4S_CONDA_MIRROR={condaMirror}");
        }
        var noProxy = BindHost == ClientHost
            ? $"127.0.0.1,localhost,{ClientHost}"
            : $"127.0.0.1,localhost,{ClientHost},{BindHost}";
        list.Add($"NO_PROXY={noProxy}");
        list.Add($"no_proxy={noProxy}");
        if (!string.IsNullOrEmpty(wslProxy))
        {
            list.Add($"HTTP_PROXY={wslProxy}");
            list.Add($"HTTPS_PROXY={wslProxy}");
            list.Add($"http_proxy={wslProxy}");
            list.Add($"https_proxy={wslProxy}");
        }
        list.Add("sh");
        list.Add(bootstrapLinux);
        list.AddRange(args);
        return list;
    }

    public async Task<string> EnsureRunningAndGetUrlAsync(Action<string, int> reportProgress, CancellationToken ct)
    {
        var facts = ReadPackageFacts();
        reportProgress($"正在检测 OpenSciDesk {facts.Version} 运行环境…", 10);

        var probe = await ProbeWslStatusAsync(ct);
        log($"WSL probe: {probe.Kind} ({probe.Distro ?? "-"}) {probe.Detail}");

        string distro;
        switch (probe.Kind)
        {
            case WslProbeKind.Ready:
                distro = probe.Distro!;
                break;
            case WslProbeKind.NeedsRootfsImport:
                distro = await EnsureDedicatedDistroAsync(facts, reportProgress, ct);
                break;
            case WslProbeKind.WslMissingOrDisabled:
            case WslProbeKind.VirtualizationDisabled:
                throw new WslSetupRequiredException(probe.Kind, probe.Detail);
            case WslProbeKind.Wsl1Only:
                throw new InvalidOperationException($"当前 WSL 发行版 {probe.Distro} 为 WSL 1。请在管理员 PowerShell 运行 wsl --set-version \"{probe.Distro}\" 2 后点击重试。");
            default:
                throw new InvalidOperationException(probe.Detail);
        }

        ActiveDistro = distro;
        var wslExe = GetWslExecutable();

        if (IsLocalhostForwardingDisabled() && (string.IsNullOrEmpty(EnvFirst("OPENSCIDESK_HOST", "OPENAI4S_HOST")) || BindHost == "0.0.0.0"))
        {
            var natIp = await GetWslIpv4Async(wslExe, distro, ct);
            if (!string.IsNullOrEmpty(natIp))
            {
                if (BindHost != "0.0.0.0") BindHost = natIp;
                ClientHost = natIp;
                log($"localhostForwarding=false detected; using WSL NAT IP {ClientHost}");
            }
        }

        var pathRes = await RunProcessCaptureAsync(wslExe, ["-d", distro, "--exec", "wslpath", "-a", appDir], cancellationToken: ct);
        var appLinux = pathRes.Stdout.Split(['\r', '\n'], StringSplitOptions.RemoveEmptyEntries).FirstOrDefault(l => l.StartsWith('/'))?.Trim();
        if (pathRes.ExitCode != 0 || string.IsNullOrEmpty(appLinux))
        {
            throw new InvalidOperationException($"WSL 无法访问安装目录（{appDir}）：{pathRes.Stderr}");
        }

        var bootstrapLinux = $"{appLinux}/wsl/bootstrap.sh";
        var payloadLinux = $"{appLinux}/payload/{facts.PayloadName}";
        activeBundleDir = facts.BundleDir;
        activeBootstrapLinux = bootstrapLinux;

        reportProgress("正在校验内核隔离环境（bubblewrap）…", 35);
        var preflight = await RunProcessCaptureAsync(wslExe, BuildBootstrapArgs(distro, bootstrapLinux, ["preflight", "x86_64"]), cancellationToken: ct);
        if (preflight.ExitCode == 10)
        {
            reportProgress("正在补全沙箱组件（bubblewrap）…", 42);
            var prep = await RunProcessCaptureAsync(wslExe, BuildBootstrapArgs(distro, bootstrapLinux, ["prepare"], "root"), cancellationToken: ct);
            if (prep.ExitCode == 0)
            {
                preflight = await RunProcessCaptureAsync(wslExe, BuildBootstrapArgs(distro, bootstrapLinux, ["preflight", "x86_64"]), cancellationToken: ct);
            }
        }
        if (preflight.ExitCode != 0)
        {
            throw new InvalidOperationException($"WSL2 隔离自检未通过：{(preflight.Stderr + " " + preflight.Stdout).Trim()}");
        }

        reportProgress("正在部署 OpenSciDesk 科研运行时（首次约需 15-30 秒）…", 55);
        var install = await RunProcessCaptureAsync(
            wslExe,
            BuildBootstrapArgs(distro, bootstrapLinux, ["install", payloadLinux, facts.PayloadDigest, facts.BundleDir]),
            cancellationToken: ct);
        if (install.ExitCode != 0)
        {
            throw new InvalidOperationException($"部署科研运行时失败：{(install.Stderr + " " + install.Stdout).Trim()}");
        }
        log($"bootstrap install: {install.Stdout.Trim()}");

        reportProgress("正在启动 OpenSciDesk 本地科研引擎…", 75);
        var alreadyServing = await IsServingOpenSciDeskAsync(wslExe, distro, bootstrapLinux, facts.BundleDir, ct);
        if (!alreadyServing)
        {
            if (IsPortReachable())
            {
                throw new InvalidOperationException($"本地端口 {AppPort} 已被其他程序占用，无法启动 OpenSciDesk。");
            }
            LaunchDetachedServer(wslExe, distro, bootstrapLinux, facts.BundleDir);

            using var handler = new HttpClientHandler { UseProxy = false };
            using var http = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(2) };
            var deadline = DateTime.UtcNow.AddSeconds(60);
            var ready = false;
            while (DateTime.UtcNow < deadline && !ct.IsCancellationRequested)
            {
                if (IsPortReachable())
                {
                    try
                    {
                        var res = await http.GetAsync($"http://{ClientHost}:{AppPort}/health", ct);
                        if (res.IsSuccessStatusCode && await IsServingOpenSciDeskAsync(wslExe, distro, bootstrapLinux, facts.BundleDir, ct))
                        {
                            ready = true;
                            break;
                        }
                    }
                    catch
                    {
                    }
                }
                await Task.Delay(400, ct);
            }
            if (!ready)
            {
                var tailRes = await RunProcessCaptureAsync(wslExe, ["-d", distro, "--exec", "sh", "-c", "tail -n 30 ~/.openscidesk/logs/app.out 2>/dev/null || true"], cancellationToken: ct);
                throw new InvalidOperationException("OpenSciDesk 服务启动超时。\n" + tailRes.Stdout.Trim());
            }
        }

        reportProgress("正在获取安全登录令牌并打开工作台…", 92);
        var urlRes = await RunProcessCaptureAsync(wslExe, BuildBootstrapArgs(distro, bootstrapLinux, ["cli", facts.BundleDir, "url"]), cancellationToken: ct);
        if (urlRes.ExitCode != 0)
        {
            throw new InvalidOperationException("无法读取安全访问地址：" + urlRes.Stderr.Trim());
        }
        var rawUrl = urlRes.Stdout
            .Split(['\r', '\n'], StringSplitOptions.RemoveEmptyEntries)
            .Select(s => s.Trim())
            .LastOrDefault(s => s.StartsWith("http://", StringComparison.OrdinalIgnoreCase) || s.StartsWith("https://", StringComparison.OrdinalIgnoreCase));
        if (string.IsNullOrEmpty(rawUrl) || !Uri.TryCreate(rawUrl, UriKind.Absolute, out var uri))
        {
            throw new InvalidOperationException("OpenSciDesk 返回的本地访问地址无效。");
        }
        var builder = new UriBuilder(uri);
        if (!string.Equals(builder.Host, ClientHost, StringComparison.OrdinalIgnoreCase))
        {
            builder.Host = ClientHost;
        }
        LoadedUrl = builder.Uri.AbsoluteUri;
        return LoadedUrl;
    }

    private void LaunchDetachedServer(string wslExe, string distro, string bootstrapLinux, string bundleDir)
    {
        var psi = new ProcessStartInfo
        {
            FileName = wslExe,
            UseShellExecute = false,
            CreateNoWindow = true,
        };
        psi.Environment["WSL_UTF8"] = "1";
        foreach (var arg in BuildBootstrapArgs(distro, bootstrapLinux, ["serve", bundleDir, BindHost, AppPort.ToString()]))
        {
            psi.ArgumentList.Add(arg);
        }
        Process.Start(psi);
    }

    private async Task<bool> IsServingOpenSciDeskAsync(string wslExe, string distro, string bootstrapLinux, string bundleDir, CancellationToken ct)
    {
        var res = await RunProcessCaptureAsync(wslExe, BuildBootstrapArgs(distro, bootstrapLinux, ["cli", bundleDir, "status"]), cancellationToken: ct);
        return res.ExitCode == 0;
    }

    private bool IsPortReachable()
    {
        try
        {
            using var client = new TcpClient();
            var task = client.ConnectAsync(ClientHost, AppPort);
            return task.Wait(350) && client.Connected;
        }
        catch
        {
            return false;
        }
    }

    public async Task StopServerAsync()
    {
        if (string.IsNullOrEmpty(ActiveDistro) || string.IsNullOrEmpty(activeBootstrapLinux) || string.IsNullOrEmpty(activeBundleDir))
        {
            return;
        }
        try
        {
            using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(8));
            await RunProcessCaptureAsync(
                GetWslExecutable(),
                BuildBootstrapArgs(ActiveDistro, activeBootstrapLinux, ["cli", activeBundleDir, "stop"]),
                cancellationToken: cts.Token);
        }
        catch
        {
        }
    }
}

internal sealed class WslSetupRequiredException : Exception
{
    public WslProbeKind Kind { get; }
    public WslSetupRequiredException(WslProbeKind kind, string message) : base(message)
    {
        Kind = kind;
    }
}
