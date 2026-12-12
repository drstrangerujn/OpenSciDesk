using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;

namespace OpenSciDesk.Windows;

internal static class SingleInstance
{
    private const byte WakeByte = 1;

    [DllImport("user32.dll")]
    private static extern bool AllowSetForegroundWindow(int processId);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetNamedPipeServerProcessId(SafeHandle pipe, out int serverProcessId);

    public static string BuildInstanceKey(string rootDir)
    {
        var sid = System.Security.Principal.WindowsIdentity.GetCurrent().User?.Value ?? Environment.UserName;
        var canonical = Path.GetFullPath(rootDir).TrimEnd(Path.DirectorySeparatorChar).ToUpperInvariant();
        var digest = SHA256.HashData(Encoding.UTF8.GetBytes(sid + "\0" + canonical));
        return Convert.ToHexString(digest)[..24];
    }

    public static bool TrySignalExisting(string key)
    {
        try
        {
            using var client = new NamedPipeClientStream(".", "OpenSciDesk-" + key, PipeDirection.Out, PipeOptions.CurrentUserOnly);
            client.Connect(2500);
            if (GetNamedPipeServerProcessId(client.SafePipeHandle, out var serverPid))
            {
                AllowSetForegroundWindow(serverPid);
            }
            client.WriteByte(WakeByte);
            return true;
        }
        catch
        {
            return false;
        }
    }

    public static async Task ServeWakePipeAsync(string key, Action onWake, CancellationToken cancellationToken)
    {
        while (!cancellationToken.IsCancellationRequested)
        {
            try
            {
                await using var server = new NamedPipeServerStream(
                    "OpenSciDesk-" + key,
                    PipeDirection.In,
                    1,
                    PipeTransmissionMode.Byte,
                    PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
                await server.WaitForConnectionAsync(cancellationToken);
                var buf = new byte[1];
                if (await server.ReadAsync(buf, cancellationToken) == 1 && buf[0] == WakeByte)
                {
                    onWake();
                }
            }
            catch (OperationCanceledException)
            {
                break;
            }
            catch (IOException)
            {
            }
        }
    }
}
