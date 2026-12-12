using System.Text.Json;

namespace OpenSciDesk.Windows;

internal static class Program
{
    public static string? SmokeOutputPath { get; private set; }
    private static readonly object LogLock = new();
    private static string? logFilePath;

    public static void Log(string message)
    {
        if (string.IsNullOrEmpty(logFilePath)) return;
        try
        {
            lock (LogLock)
            {
                Directory.CreateDirectory(Path.GetDirectoryName(logFilePath)!);
                File.AppendAllText(logFilePath, $"[{DateTimeOffset.Now:yyyy-MM-dd HH:mm:ss}] {message}{Environment.NewLine}");
            }
        }
        catch
        {
        }
    }

    [STAThread]
    private static int Main(string[] args)
    {
        var appDir = AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar);
        var localData = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "OpenSciDesk");
        logFilePath = Path.Combine(localData, "logs", "desktop.log");

        if (args is ["--smoke-test", var smokeOut] && Path.IsPathFullyQualified(smokeOut))
        {
            SmokeOutputPath = smokeOut;
            if (File.Exists(smokeOut)) File.Delete(smokeOut);
        }
        else if (args.Length > 0)
        {
            return 2;
        }

        using var instanceCts = new CancellationTokenSource();
        Mutex? mutex = null;
        if (SmokeOutputPath == null)
        {
            var key = SingleInstance.BuildInstanceKey(appDir);
            mutex = new Mutex(true, @"Local\OpenSciDesk-" + key, out var createdNew);
            if (!createdNew)
            {
                SingleInstance.TrySignalExisting(key);
                mutex.Dispose();
                return 0;
            }
        }

        ApplicationConfiguration.Initialize();
        var window = new MainWindow(appDir);
        if (SmokeOutputPath == null)
        {
            var key = SingleInstance.BuildInstanceKey(appDir);
            _ = SingleInstance.ServeWakePipeAsync(key, window.RestoreWindow, instanceCts.Token);
        }

        Application.ThreadException += (_, e) => Log($"ThreadException: {e.Exception}");
        AppDomain.CurrentDomain.UnhandledException += (_, e) => Log($"UnhandledException: {e.ExceptionObject}");

        Application.Run(window);
        instanceCts.Cancel();
        mutex?.Dispose();

        if (SmokeOutputPath != null)
        {
            try
            {
                using var doc = JsonDocument.Parse(File.ReadAllText(SmokeOutputPath));
                return doc.RootElement.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.True ? 0 : 1;
            }
            catch
            {
                return 1;
            }
        }
        return 0;
    }
}
