using System.Drawing.Imaging;
using System.Reflection;
using System.Text.Json;
using AFKLocalAI.App;

internal static class SetupRecoveryFixture
{
    private const BindingFlags PrivateInstance = BindingFlags.Instance | BindingFlags.NonPublic;

    public static void Run(Action<string, bool> check, string? captureFile = null)
    {
        var previousContext = SynchronizationContext.Current;
        var root = Directory.GetCurrentDirectory();
        var scratch = Path.Combine(root, "build", "dotnet-core-tests", Guid.NewGuid().ToString("N"));
        try
        {
            var paths = AppPaths.ForCurrentUser(scratch, root);
            var product = ProductInfo.Load(Path.Combine(root, "installer", "version.json"));
            using var icon = AppIcon.Create();
            using var form = new MainForm(paths, product, aboutOnly: true, icon)
            {
                StartPosition = FormStartPosition.Manual,
                Location = new Point(-10_000, -10_000),
            };
            if (captureFile is not null) form.Show();
            Invoke(form, "RenderSetup");
            var summary = JsonSerializer.Deserialize<PreflightSummary>("""
                {"overall":"RECOVERABLE_BLOCKER","code":"PREFLIGHT-WSL-UNHEALTHY",
                 "components":{"platform":"SUPPORTED","windows_virtualization":"READY",
                  "wsl":"WSL_UNHEALTHY","docker":"DOCKER_NOT_INSTALLED"},
                 "user_message":["AFK AI cannot continue yet.",
                   "The Windows Subsystem for Linux is installed but did not respond, so AFK AI cannot",
                   "confirm Docker will start."]}
                """)!;
            Invoke(form, "UpdatePreflightDisplay", summary);
            form.PerformLayout();
            var primary = (Button)Control(form, "_primary");
            var message = Control(form, "_setupMessage");
            var status = Control(form, "_status");
            check("setup headline identifies the active WSL blocker",
                Control(form, "_headline").Text == "WSL needs repair");
            check("setup puts recovery cause and action before the checklist",
                Top(message) < Top(primary) && Top(primary) < Top(status) &&
                message.Text.StartsWith("The Windows Subsystem for Linux is installed", StringComparison.Ordinal));
            check("setup accessible action follows its visible name",
                primary.Text == "Repair WSL runtime" && primary.AccessibilityObject.Name == primary.Text);
            check("setup action row presents recovery and recheck together",
                primary.Parent?.Controls.OfType<Button>().Select(button => button.Text)
                    .SequenceEqual(new[] { "Repair WSL runtime", "Check again" }) == true);

            if (captureFile is not null)
            {
                using var bitmap = new Bitmap(form.Width, form.Height);
                form.DrawToBitmap(bitmap, new Rectangle(Point.Empty, form.Size));
                bitmap.Save(captureFile, ImageFormat.Png);
            }

            Invoke(form, "UpdatePreflightDisplay", new PreflightSummary { Overall = "READY", Code = "PREFLIGHT-READY" });
            check("setup keeps the ready path and its accessible name",
                Control(form, "_headline").Text == "This PC is ready for AFK AI" &&
                primary.Text == "Set up AFK AI" && primary.AccessibilityObject.Name == primary.Text);
            Invoke(form, "UpdatePreflightDisplay", new PreflightSummary { Overall = "UNKNOWN", Code = "unexpected" });
            check("an unknown preflight keeps check again available",
                Control(form, "_headline").Text == "Setup needs your attention" && primary.Text == "Check again");

            Invoke(form, "RenderHome");
            var home = (Button)Control(form, "_homePrimary");
            check("home accessible action follows its visible name", home.AccessibilityObject.Name == home.Text);
        }
        finally
        {
            // WinForms can install a UI context on the console test thread without a message loop.
            SynchronizationContext.SetSynchronizationContext(previousContext);
            if (Directory.Exists(scratch)) Directory.Delete(scratch, recursive: true);
        }
        check("setup fixture preserves the native console test context",
            ReferenceEquals(SynchronizationContext.Current, previousContext));
    }

    private static int Top(Control control)
    {
        var top = 0;
        for (Control? child = control; child is not null; child = child.Parent) top += child.Top;
        return top;
    }

    private static Control Control(MainForm form, string field) =>
        (Control)typeof(MainForm).GetField(field, PrivateInstance)!.GetValue(form)!;

    private static void Invoke(MainForm form, string method, params object[] arguments) =>
        typeof(MainForm).GetMethod(method, PrivateInstance)!.Invoke(form, arguments);
}
