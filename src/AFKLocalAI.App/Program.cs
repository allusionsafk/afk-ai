using System.Diagnostics;
using System.Text;
using System.Text.Json;

namespace AFKLocalAI.App;

public enum AppMode { Setup, Home }

public static class AppModeResolver
{
    /// <summary>Which screen opens. Never what it says: Home asks the engine.</summary>
    public static AppMode Resolve(ProvisioningState state) => state.SetupCompleted ? AppMode.Home : AppMode.Setup;
}

public static class AppIdentity
{
    public const string SingleInstanceMutexName = @"Local\AFKLocalAI-8A8A2D4D-CE75-4A2D-A39B-56B4206F93D0";
}

public static class CommandLineFailurePolicy
{
    public static bool ShouldShowDialog(IEnumerable<string> arguments) =>
        !arguments.Any(argument =>
            argument.Equals("--silent", StringComparison.OrdinalIgnoreCase) ||
            argument.Equals("--self-test", StringComparison.OrdinalIgnoreCase));

    public static string Format(Exception exception) =>
        $"AFK LocalAI could not start: {exception}";
}

public sealed record CommandLineOptions(
    bool SelfTest = false,
    bool Diagnostics = false,
    bool DataFolder = false,
    bool About = false,
    bool Stop = false,
    bool Silent = false,
    string? DataRoot = null,
    bool EmbeddedChat = false)
{
    public static CommandLineOptions Parse(string[] arguments)
    {
        var result = new CommandLineOptions();
        for (var index = 0; index < arguments.Length; index++)
        {
            var argument = arguments[index];
            result = argument switch
            {
                "--self-test" => result with { SelfTest = true },
                "--diagnostics" => result with { Diagnostics = true },
                "--data-folder" => result with { DataFolder = true },
                "--about" => result with { About = true },
                "--stop" => result with { Stop = true },
                "--silent" => result with { Silent = true },
                "--embedded-chat" => result with { EmbeddedChat = true },
                "--data-root" when index + 1 < arguments.Length =>
                    result with { DataRoot = Path.GetFullPath(arguments[++index]) },
                _ => throw new ArgumentException($"Unknown or incomplete AFK LocalAI option '{argument}'.")
            };
        }
        return result;
    }
}

/// <summary>
/// The uninstaller's stop. Stops only what ownership is proven for, and never
/// fails the uninstall: a missing or damaged runtime means nothing provable can
/// be stopped, which is reported and treated as done.
/// </summary>
public static class UninstallStop
{
    public static int Run(AppPaths paths)
    {
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromMinutes(3));
            new HiddenProcessRunner().RunAsync(new ProvisioningController(paths).Stop(), null, timeout.Token)
                .GetAwaiter().GetResult();
        }
        catch (Exception exception) when (exception is System.ComponentModel.Win32Exception or OperationCanceledException or InvalidOperationException or IOException)
        {
            try
            {
                using var error = new StreamWriter(Console.OpenStandardError());
                error.WriteLine($"AFK AI stop skipped ({exception.GetType().Name}). Docker Desktop, Ollama and models were left untouched.");
            }
            catch (IOException) { }
        }
        return 0;
    }
}

public sealed record SelfTestSummary(
    string Product,
    string Version,
    bool Success,
    IReadOnlyDictionary<string, bool> Checks)
{
    public string ToJson() => JsonSerializer.Serialize(this, new JsonSerializerOptions
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower
    });
}

public static class SelfTestRunner
{
    public static SelfTestSummary Run(AppPaths paths, ProductInfo product)
    {
        var controller = new ProvisioningController(paths);
        var checks = new SortedDictionary<string, bool>(StringComparer.Ordinal)
        {
            ["architecture_x64"] = Environment.Is64BitProcess,
            ["metadata_valid"] = product.ProductName == "AFK LocalAI" && product.ExecutableName == "AFKLocalAI.exe",
            ["data_outside_program"] = !paths.DataRoot.StartsWith(paths.ProgramRoot, StringComparison.OrdinalIgnoreCase),
            ["preflight_present"] = File.Exists(Path.Combine(paths.ProgramRoot, "installer", "Get-Preflight.ps1")),
            ["recovery_present"] = File.Exists(Path.Combine(paths.ProgramRoot, "installer", "Invoke-Recovery.ps1")),
            ["owned_runtime_present"] = File.Exists(controller.RuntimeInterpreter),
            ["engine_entry_present"] = File.Exists(controller.EngineEntryPoint)
        };
        // An installed build carries its manifest; there, every executed file must
        // match it. (A development tree has no manifest to check against.)
        if (File.Exists(Path.Combine(paths.ProgramRoot, "payload-manifest.json")))
            checks["installation_intact"] = InstallationIntegrity.Verify(paths.ProgramRoot).Intact;
        try
        {
            var store = new ProvisioningStateStore(paths);
            var state = store.LoadOrCreate();
            store.SaveAtomic(state);
            checks["state_roundtrip"] = store.LoadOrCreate().SchemaVersion == ProvisioningState.CurrentSchemaVersion;
        }
        catch { checks["state_roundtrip"] = false; }

        foreach (var spec in new[]
                 {
                     controller.Preflight(), controller.Recovery("PREFLIGHT-READY", "retry"), controller.Provision(),
                     controller.Status(liveness: true), controller.Start(), controller.Stop()
                 })
        {
            var info = spec.CreateStartInfo();
            checks[$"{spec.Purpose}_hidden"] =
                info.CreateNoWindow && !info.UseShellExecute && info.WindowStyle == ProcessWindowStyle.Hidden;
        }
        return new SelfTestSummary(product.ProductName, product.DisplayVersion, checks.Values.All(value => value), checks);
    }
}

internal static class Program
{
    [STAThread]
    private static int Main(string[] arguments)
    {
        var showFailureDialog = CommandLineFailurePolicy.ShouldShowDialog(arguments);
        try
        {
            var options = CommandLineOptions.Parse(arguments);
            var product = ProductInfo.Load(Path.Combine(AppContext.BaseDirectory, "version.json"));
            var paths = AppPaths.ForCurrentUser(options.DataRoot);

            if (options.SelfTest)
            {
                var summary = SelfTestRunner.Run(paths, product);
                WriteStandardOutput(summary.ToJson());
                return summary.Success ? 0 : 1;
            }
            if (options.Stop) return UninstallStop.Run(paths);
            if (options.Diagnostics || options.DataFolder)
            {
                paths.EnsureUserDirectories();
                if (options.Diagnostics)
                {
                    var report = DiagnosticsWriter.CreateAsync(paths, product, new ProvisioningController(paths),
                        new HiddenProcessRunner(), InstallationIntegrity.Verify(paths.ProgramRoot), null,
                        CancellationToken.None).GetAwaiter().GetResult();
                    Process.Start(new ProcessStartInfo("explorer.exe", $"/select,\"{report}\"") { UseShellExecute = true });
                    return 0;
                }
                OpenPath(paths.DataRoot);
                return 0;
            }

            using var mutex = new Mutex(initiallyOwned: true, AppIdentity.SingleInstanceMutexName, out var created);
            if (!created) return 0;
            ApplicationConfiguration.Initialize();
            using var icon = AppIcon.Create();
            Application.Run(new MainForm(paths, product, options.About, icon, options.EmbeddedChat));
            return 0;
        }
        catch (Exception exception)
        {
            if (showFailureDialog)
                MessageBox.Show(
                    $"AFK LocalAI could not start.\n\n{exception.Message}",
                    "AFK LocalAI",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            else
                WriteStandardError(CommandLineFailurePolicy.Format(exception));
            return 1;
        }
    }

    private static void OpenPath(string path) =>
        Process.Start(new ProcessStartInfo("explorer.exe", $"\"{path}\"") { UseShellExecute = true });

    private static void WriteStandardOutput(string value)
    {
        WriteStandardStream(Console.OpenStandardOutput(), value);
    }

    private static void WriteStandardError(string value)
    {
        WriteStandardStream(Console.OpenStandardError(), value);
    }

    private static void WriteStandardStream(Stream stream, string value)
    {
        var bytes = Encoding.UTF8.GetBytes(value + Environment.NewLine);
        using (stream)
        {
            stream.Write(bytes, 0, bytes.Length);
            stream.Flush();
        }
    }
}
