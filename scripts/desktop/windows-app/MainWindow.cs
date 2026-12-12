using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace OpenSciDesk.Windows;

internal sealed class MainWindow : Form
{
    private readonly string appDir;
    private readonly WslBackend backend;
    private readonly CancellationTokenSource lifetime = new();
    private readonly bool isChinese = CultureInfo.CurrentUICulture.Name.StartsWith("zh", StringComparison.OrdinalIgnoreCase);

    private WebView2? web;
    private readonly Panel splashPanel = new() { Dock = DockStyle.Fill, BackColor = Color.FromArgb(248, 249, 252) };
    private readonly Label titleLabel = new() { AutoSize = true, Font = new Font("Segoe UI", 22, FontStyle.Bold), ForeColor = Color.FromArgb(20, 26, 38) };
    private readonly Label statusLabel = new() { AutoSize = true, MaximumSize = new Size(700, 0), Font = new Font("Segoe UI", 11), ForeColor = Color.FromArgb(62, 72, 92) };
    private readonly ProgressBar progressBar = new() { Width = 520, Height = 10, Style = ProgressBarStyle.Continuous, Minimum = 0, Maximum = 100, Value = 5 };
    private readonly TextBox errorDetailBox = new() { Width = 680, Height = 110, Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical, Visible = false, BackColor = Color.FromArgb(241, 243, 247), BorderStyle = BorderStyle.FixedSingle, Font = new Font("Consolas", 9.5f) };
    private readonly FlowLayoutPanel actionButtons = new() { AutoSize = true, FlowDirection = FlowDirection.LeftToRight, WrapContents = true };
    private readonly Button enableWslBtn = new() { AutoSize = true, Padding = new Padding(12, 6, 12, 6), Visible = false, BackColor = Color.FromArgb(24, 90, 219), ForeColor = Color.White, FlatStyle = FlatStyle.Flat };
    private readonly Button retryBtn = new() { AutoSize = true, Padding = new Padding(12, 6, 12, 6), Visible = false };
    private readonly Button openBrowserBtn = new() { AutoSize = true, Padding = new Padding(12, 6, 12, 6), Visible = false };
    private readonly Button openLogBtn = new() { AutoSize = true, Padding = new Padding(10, 6, 10, 6), Visible = false };

    private readonly NotifyIcon tray;
    private bool allowQuit;
    private bool startupInProgress;
    private string? activeAppUrl;
    private CoreWebView2Environment? webEnv;

    public MainWindow(string appDir)
    {
        this.appDir = appDir;
        backend = new WslBackend(appDir, Program.Log);

        AutoScaleMode = AutoScaleMode.Dpi;
        AutoScaleDimensions = new SizeF(96, 96);
        Text = "OpenSciDesk";
        Width = 1320;
        Height = 860;
        MinimumSize = new Size(880, 620);
        StartPosition = FormStartPosition.CenterScreen;

        try
        {
            Icon = Icon.ExtractAssociatedIcon(Environment.ProcessPath!) ?? SystemIcons.Application;
        }
        catch
        {
            Icon = SystemIcons.Application;
        }

        titleLabel.Text = "OpenSciDesk";
        statusLabel.Text = T("正在准备 OpenSciDesk 桌面环境…", "Preparing OpenSciDesk desktop workbench…");
        enableWslBtn.Text = T("一键启用本地安全运行环境 (WSL2)", "Enable WSL2 Runtime Environment");
        retryBtn.Text = T("重新检测并启动", "Retry");
        openBrowserBtn.Text = T("在系统浏览器中打开", "Open in Browser");
        openLogBtn.Text = T("查看运行日志", "Open Logs");

        enableWslBtn.FlatAppearance.BorderSize = 0;
        enableWslBtn.Click += async (_, _) => await OnEnableWslClickedAsync();
        retryBtn.Click += async (_, _) => await StartWorkbenchAsync();
        openBrowserBtn.Click += (_, _) => LaunchInExternalBrowserOrEdgeApp(activeAppUrl);
        openLogBtn.Click += (_, _) => OpenLogsFolder();

        actionButtons.Controls.AddRange([enableWslBtn, retryBtn, openBrowserBtn, openLogBtn]);

        var stack = new FlowLayoutPanel
        {
            AutoSize = true,
            FlowDirection = FlowDirection.TopDown,
            WrapContents = false,
            Anchor = AnchorStyles.None,
            MaximumSize = new Size(740, 0),
        };
        titleLabel.Margin = new Padding(0, 0, 0, 10);
        statusLabel.Margin = new Padding(0, 0, 0, 16);
        progressBar.Margin = new Padding(0, 0, 0, 18);
        errorDetailBox.Margin = new Padding(0, 0, 0, 14);
        actionButtons.Margin = new Padding(0, 4, 0, 0);
        stack.Controls.AddRange([titleLabel, statusLabel, progressBar, errorDetailBox, actionButtons]);

        var layout = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 1 };
        layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        layout.Controls.Add(stack, 0, 0);
        splashPanel.Controls.Add(layout);
        Controls.Add(splashPanel);

        var menu = new ContextMenuStrip();
        menu.Items.Add(T("打开 OpenSciDesk 窗口", "Open OpenSciDesk"), null, (_, _) => RestoreWindow());
        menu.Items.Add(T("重新加载工作台", "Reload Workbench"), null, (_, _) => web?.Reload());
        menu.Items.Add(T("在浏览器中打开", "Open in Browser"), null, (_, _) => LaunchInExternalBrowserOrEdgeApp(activeAppUrl));
        menu.Items.Add(T("查看运行日志", "Open Logs"), null, (_, _) => OpenLogsFolder());
        menu.Items.Add(new ToolStripSeparator());
        menu.Items.Add(T("退出并停止服务", "Quit and Stop Server"), null, async (_, _) => await QuitAndStopAsync());

        tray = new NotifyIcon
        {
            Icon = Icon,
            Text = "OpenSciDesk",
            ContextMenuStrip = menu,
            Visible = Program.SmokeOutputPath == null,
        };
        tray.DoubleClick += (_, _) => RestoreWindow();

        Shown += async (_, _) =>
        {
            if (Program.SmokeOutputPath != null)
            {
                await RunSmokeAsync(Program.SmokeOutputPath);
                return;
            }
            await StartWorkbenchAsync();
        };
    }

    private string T(string zh, string en) => isChinese ? zh : en;

    public void RestoreWindow()
    {
        if (InvokeRequired)
        {
            BeginInvoke(RestoreWindow);
            return;
        }
        Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
    }

    private void SetProgress(string text, int percent)
    {
        if (InvokeRequired)
        {
            BeginInvoke(() => SetProgress(text, percent));
            return;
        }
        enableWslBtn.Visible = false;
        retryBtn.Visible = false;
        openBrowserBtn.Visible = false;
        openLogBtn.Visible = false;
        errorDetailBox.Visible = false;
        progressBar.Visible = true;
        progressBar.Value = Math.Clamp(percent, 0, 100);
        statusLabel.ForeColor = Color.FromArgb(62, 72, 92);
        statusLabel.Text = text;
        splashPanel.Show();
        splashPanel.BringToFront();
    }

    private void ShowError(string headline, string detail, bool showWslButton = false, bool showBrowserFallback = false)
    {
        if (InvokeRequired)
        {
            BeginInvoke(() => ShowError(headline, detail, showWslButton, showBrowserFallback));
            return;
        }
        progressBar.Visible = false;
        statusLabel.ForeColor = Color.FromArgb(180, 35, 24);
        statusLabel.Text = headline;
        if (!string.IsNullOrWhiteSpace(detail))
        {
            errorDetailBox.Text = detail.Trim();
            errorDetailBox.Visible = true;
        }
        enableWslBtn.Visible = showWslButton;
        retryBtn.Visible = true;
        openBrowserBtn.Visible = showBrowserFallback && !string.IsNullOrEmpty(activeAppUrl);
        openLogBtn.Visible = true;
        splashPanel.Show();
        splashPanel.BringToFront();
        if (web != null) web.Visible = false;
    }

    private async Task OnEnableWslClickedAsync()
    {
        enableWslBtn.Enabled = false;
        try
        {
            SetProgress(T("请在系统弹出的权限确认窗口中允许开启 WSL2…", "Please approve the elevation prompt to enable WSL2…"), 20);
            var launched = await Task.Run(WslBackend.EnableWsl2Elevated);
            if (!launched)
            {
                ShowError(
                    T("未能自动启动 WSL2 开启向导（可能取消了管理员授权）。", "Could not run the WSL2 elevation step."),
                    T("您也可以右键开始菜单以管理员身份打开 PowerShell，运行：wsl --install --no-distribution，完成后重启电脑再打开 OpenSciDesk。", "Or run `wsl --install --no-distribution` in an Administrator PowerShell, reboot if prompted, then click Retry."),
                    showWslButton: true);
                return;
            }
            ShowError(
                T("WSL2 组件安装命令已运行。若是全新电脑首次开启，请重启一次 Windows，然后重新打开 OpenSciDesk；如果系统未要求重启，可直接点击“重新检测并启动”。", "WSL2 component setup finished. If this is the first time enabling virtualization on this PC, please reboot Windows once; otherwise click Retry."),
                string.Empty,
                showWslButton: false);
        }
        finally
        {
            enableWslBtn.Enabled = true;
        }
    }

    private async Task StartWorkbenchAsync()
    {
        if (startupInProgress || IsDisposed) return;
        startupInProgress = true;
        try
        {
            SetProgress(T("正在启动 OpenSciDesk…", "Starting OpenSciDesk…"), 8);
            var appUrl = await backend.EnsureRunningAndGetUrlAsync(SetProgress, lifetime.Token);
            activeAppUrl = appUrl;
            SetProgress(T("正在加载 OpenSciDesk 桌面界面…", "Loading OpenSciDesk workbench…"), 96);
            await OpenInWebViewAsync(appUrl);
        }
        catch (WslSetupRequiredException wslEx)
        {
            if (wslEx.Kind == WslProbeKind.WslMissingOrDisabled)
            {
                ShowError(
                    T("当前电脑尚未启用 Windows 本地安全运行环境（WSL2 / 虚拟机平台）。", "Windows WSL2 / Virtual Machine Platform is not enabled yet."),
                    T("点击下方按钮即可一键启用（如为首次启用，系统提示后重启一次电脑即可自动开箱运行）。", "Click the button below to enable WSL2 automatically (a reboot may be required the first time)."),
                    showWslButton: true);
            }
            else
            {
                ShowError(
                    T("BIOS / 系统硬件虚拟化未开启，无法运行本地科研隔离沙箱。", "Hardware virtualization is disabled in BIOS/UEFI."),
                    wslEx.Message,
                    showWslButton: false);
            }
        }
        catch (WebView2RuntimeNotFoundException)
        {
            Program.Log("WebView2 runtime missing; offering external Edge/browser fallback.");
            if (!string.IsNullOrEmpty(activeAppUrl))
            {
                LaunchInExternalBrowserOrEdgeApp(activeAppUrl);
            }
            ShowError(
                T("未检测到 Microsoft Edge WebView2 运行时，已尝试在浏览器窗口为您打开 OpenSciDesk。", "Microsoft Edge WebView2 Runtime is missing; launched in browser instead."),
                T("您也可以安装 Microsoft Edge WebView2 Runtime 以获得完整桌面内嵌窗口体验。", "Install the Microsoft Edge WebView2 Evergreen Runtime for embedded window mode."),
                showBrowserFallback: true);
        }
        catch (OperationCanceledException)
        {
        }
        catch (Exception ex)
        {
            Program.Log($"Startup failed: {ex}");
            ShowError(
                T("启动 OpenSciDesk 遇到问题：", "Failed to start OpenSciDesk:"),
                ex.Message,
                showBrowserFallback: !string.IsNullOrEmpty(activeAppUrl));
        }
        finally
        {
            startupInProgress = false;
        }
    }

    private async Task EnsureWebViewInitializedAsync()
    {
        if (web?.CoreWebView2 != null) return;

        var userDataFolder = Path.Combine(backend.LocalDataRoot, "webview2");
        Directory.CreateDirectory(userDataFolder);
        webEnv ??= await CoreWebView2Environment.CreateAsync(null, userDataFolder);

        if (web == null || web.IsDisposed)
        {
            web = new WebView2
            {
                Dock = DockStyle.Fill,
                Visible = false,
                DefaultBackgroundColor = Color.White,
            };
            Controls.Add(web);
        }

        await web.EnsureCoreWebView2Async(webEnv);
        var core = web.CoreWebView2;
        core.Settings.AreDevToolsEnabled = true;
        core.Settings.IsStatusBarEnabled = false;
        core.Settings.IsSwipeNavigationEnabled = false;

        core.NewWindowRequested += (_, e) =>
        {
            if (IsExternalUri(e.Uri))
            {
                e.Handled = true;
                OpenExternalUrl(e.Uri);
            }
        };

        core.NavigationStarting += (_, e) =>
        {
            if (IsExternalUri(e.Uri))
            {
                e.Cancel = true;
                OpenExternalUrl(e.Uri);
            }
        };

        core.NavigationCompleted += (_, e) =>
        {
            if (Program.SmokeOutputPath != null) return;
            if (!e.IsSuccess && e.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled)
            {
                ShowError(
                    T($"界面加载失败（{e.WebErrorStatus}）", $"Failed to load workbench ({e.WebErrorStatus})"),
                    T("后台服务仍在运行，请点击重试或在系统浏览器中打开。", "The backend is still running. Click Retry or Open in Browser."),
                    showBrowserFallback: true);
                return;
            }
            if (web != null)
            {
                web.Visible = true;
                web.BringToFront();
                web.Focus();
            }
            splashPanel.Hide();
        };
    }

    private async Task OpenInWebViewAsync(string url)
    {
        await EnsureWebViewInitializedAsync();
        web!.Source = new Uri(url);
    }

    private bool IsExternalUri(string? uri)
    {
        if (string.IsNullOrWhiteSpace(uri) || uri.StartsWith("about:", StringComparison.OrdinalIgnoreCase) || uri.StartsWith("data:", StringComparison.OrdinalIgnoreCase) || uri.StartsWith("blob:", StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }
        if (!Uri.TryCreate(uri, UriKind.Absolute, out var parsed)) return false;
        if (parsed.Scheme is not ("http" or "https")) return true;
        var isLocalHost = string.Equals(parsed.Host, backend.ClientHost, StringComparison.OrdinalIgnoreCase)
            || string.Equals(parsed.Host, "127.0.0.1", StringComparison.OrdinalIgnoreCase)
            || string.Equals(parsed.Host, "localhost", StringComparison.OrdinalIgnoreCase);
        return !(isLocalHost && parsed.Port == backend.AppPort);
    }

    private static void OpenExternalUrl(string uri)
    {
        try
        {
            Process.Start(new ProcessStartInfo(uri) { UseShellExecute = true });
        }
        catch (Exception ex)
        {
            Program.Log($"Failed to open external URL: {ex.Message}");
        }
    }

    private static string? FindEdgeOrChrome()
    {
        string[] candidates =
        [
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), "Microsoft", "Edge", "Application", "msedge.exe"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Microsoft", "Edge", "Application", "msedge.exe"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Microsoft", "Edge", "Application", "msedge.exe"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Google", "Chrome", "Application", "chrome.exe"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), "Google", "Chrome", "Application", "chrome.exe"),
        ];
        return candidates.FirstOrDefault(File.Exists);
    }

    private static void LaunchInExternalBrowserOrEdgeApp(string? url)
    {
        if (string.IsNullOrWhiteSpace(url)) return;
        try
        {
            var exe = FindEdgeOrChrome();
            if (exe != null)
            {
                Process.Start(new ProcessStartInfo(exe, $"--app={url}") { UseShellExecute = false });
                return;
            }
            Process.Start(new ProcessStartInfo(url) { UseShellExecute = true });
        }
        catch
        {
        }
    }

    private void OpenLogsFolder()
    {
        try
        {
            var dir = Path.Combine(backend.LocalDataRoot, "logs");
            Directory.CreateDirectory(dir);
            Process.Start(new ProcessStartInfo(dir) { UseShellExecute = true });
        }
        catch
        {
        }
    }

    private async Task DisposeWebViewAndWaitAsync()
    {
        var currentWeb = web;
        var currentEnv = webEnv;
        web = null;
        webEnv = null;
        if (currentWeb == null) return;

        Task? exitedTask = null;
        if (currentEnv != null)
        {
            var tcs = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            currentEnv.BrowserProcessExited += (_, _) => tcs.TrySetResult();
            exitedTask = tcs.Task;
        }
        Controls.Remove(currentWeb);
        currentWeb.Dispose();
        if (exitedTask != null)
        {
            await Task.WhenAny(exitedTask, Task.Delay(3000));
        }
    }

    private async Task RunSmokeAsync(string outputPath)
    {
        var errors = new List<string>();
        string? webviewVersion = null;
        string? wslState = null;
        try
        {
            var facts = backend.ReadPackageFacts();
            SetProgress($"Smoke test v{facts.Version}", 50);

            using var probeCts = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token);
            probeCts.CancelAfter(TimeSpan.FromSeconds(15));
            try
            {
                var probe = await backend.ProbeWslStatusAsync(probeCts.Token);
                wslState = probe.Kind.ToString();
            }
            catch (OperationCanceledException)
            {
                wslState = "ProbeTimeout";
            }

            await EnsureWebViewInitializedAsync();
            webviewVersion = webEnv?.BrowserVersionString;

            var navDone = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            web!.CoreWebView2.NavigationCompleted += (_, e) => navDone.TrySetResult(e.IsSuccess);
            web.CoreWebView2.NavigateToString("<!doctype html><title>OpenSciDesk</title><h1>OK</h1>");
            var completed = await Task.WhenAny(navDone.Task, Task.Delay(15000));
            if (completed != navDone.Task || !await navDone.Task)
            {
                errors.Add("WebView2 NavigateToString did not complete cleanly");
            }

            await DisposeWebViewAndWaitAsync();

            var payload = new Dictionary<string, object?>
            {
                ["ok"] = errors.Count == 0 && !string.IsNullOrEmpty(webviewVersion),
                ["version"] = facts.Version,
                ["webview2_version"] = webviewVersion,
                ["wsl_state"] = wslState,
                ["errors"] = errors,
            };
            Directory.CreateDirectory(Path.GetDirectoryName(outputPath)!);
            File.WriteAllText(outputPath, JsonSerializer.Serialize(payload, new JsonSerializerOptions { WriteIndented = true }));
        }
        catch (Exception ex)
        {
            errors.Add(ex.ToString());
            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(outputPath)!);
                File.WriteAllText(outputPath, JsonSerializer.Serialize(new
                {
                    ok = false,
                    webview2_version = webviewVersion,
                    wsl_state = wslState,
                    errors,
                }, new JsonSerializerOptions { WriteIndented = true }));
            }
            catch
            {
            }
        }
        finally
        {
            allowQuit = true;
            Close();
        }
    }

    private async Task QuitAndStopAsync()
    {
        tray.Visible = false;
        allowQuit = true;
        await backend.StopServerAsync();
        await DisposeWebViewAndWaitAsync();
        Close();
    }

    protected override async void OnFormClosing(FormClosingEventArgs e)
    {
        if (!allowQuit && e.CloseReason == CloseReason.UserClosing && Program.SmokeOutputPath == null)
        {
            e.Cancel = true;
            allowQuit = true;
            tray.Visible = false;
            lifetime.Cancel();
            await backend.StopServerAsync();
            await DisposeWebViewAndWaitAsync();
            Close();
            return;
        }
        tray.Visible = false;
        tray.Dispose();
        lifetime.Cancel();
        base.OnFormClosing(e);
    }
}
