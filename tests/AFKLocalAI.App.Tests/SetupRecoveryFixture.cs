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

            var rail = Descendants(form).OfType<Button>().Where(b => b.AccessibleDescription == "Workspace navigation").ToArray();
            check("one window exposes chat, setup, models, performance and help without launch flags",
                new[] { "Chat", "Setup & repair", "Models", "Performance", "Help & data" }.All(title => rail.Any(b => b.Text == title)));
            check("navigation does not launch the browser or Explorer", !rail.Any(b => b.Text is "Support" or "Data folder"));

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
            void Capture(string suffix)
            {
                if (captureFile is null) return;
                form.PerformLayout();
                using var image = new Bitmap(form.Width, form.Height);
                form.DrawToBitmap(image, new Rectangle(Point.Empty, form.Size));
                image.Save(Path.ChangeExtension(captureFile, suffix + ".png"), ImageFormat.Png);
            }
            Capture("home");
            var now = DateTimeOffset.UtcNow;
            typeof(MainForm).GetField("_home", PrivateInstance)!.SetValue(form,
                new HomeModel(HomeKind.Ready, null, new(now, "qwen3.5:9b", "http://127.0.0.1:3000/", false),
                    now, "Your chat service is available on this PC.", false));
            Invoke(form, "RenderHomeState");
            check("ready fixture keeps a single chat action", home.Enabled && home.Text == "Open Chat");
            Capture("ready");
            Invoke(form, "SetHomeDetails", true);
            check("expanded details reclaim the illustration space", !Control(form, "_homeArt").Visible);
            Invoke(form, "SetHomeDetails", false);
            Invoke(form, "ShowHelp");
            check("diagnostics are explained before creating a report", Descendants(form).Any(c => c.Text == "Create local report"));
            check("help opens without starting an external process or setting a default action", form.AcceptButton is null);
            Capture("help");
            Invoke(form, "ShowChatChoice");
            check("chat opt-in offers explicit local choice", Descendants(form).Any(c => c.Text == "Chat in this window"));
            check("no external handoff by default", form.AcceptButton is null);
            Capture("chat");
            check("embedded artwork is present in both views",
                typeof(MainForm).Assembly.GetManifestResourceNames().Count(name => name.EndsWith(".png", StringComparison.Ordinal)) >= 2);
            check("choice alone does not create a WebView", typeof(MainForm).GetField("_chat", PrivateInstance)!.GetValue(form) is null);
            var sample = Path.Combine(scratch, "local-preview.txt");
            Directory.CreateDirectory(scratch);
            File.WriteAllText(sample, new string('x', 270000));
            Invoke(form, "ShowDocument", "Test preview", sample);
            check("report preview is bounded and read-only",
                Descendants(form).OfType<TextBox>().Any(box => box.ReadOnly && box.TextLength == 256 * 1024));
            Invoke(form, "ShowDocument", "Test preview", sample + ".missing");
            check("missing report offers recovery", Descendants(form).Any(c => c.Text.StartsWith("This file could not be read", StringComparison.Ordinal)));
            if (captureFile is not null)
            {
                form.Size = new Size(980, 650);
                Invoke(form, "ShowChatChoice");
                Capture("compact");
                check("chat choices fit the smaller window or scroll", Descendants(form).OfType<Button>()
                    .Where(b => b.Text == "Chat in this window").All(b => Top(b) < form.Height || b.Parent is ScrollableControl { AutoScroll: true }));
                var pending = (Task<bool>)typeof(MainForm).GetMethod("AskAsync", PrivateInstance)!
                    .Invoke(form, new object[] { "Change settings?", "This is a test.", "Apply choice" })!;
                var cancel = Descendants(form).OfType<Button>().Single(b => b.Text == "Go back");
                check("confirmation starts on cancel with no default", form.AcceptButton is null && cancel.CanSelect);
                cancel.PerformClick();
                for (int i = 0; i < 100 && !pending.IsCompleted; i++) { Application.DoEvents(); Thread.Sleep(2); }
                check("cancelling stays in this window without applying", pending.IsCompletedSuccessfully && !pending.Result && form.Visible);
            }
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

    private static IEnumerable<Control> Descendants(Control parent)
    {
        foreach (Control child in parent.Controls)
        {
            yield return child;
            foreach (var nested in Descendants(child)) yield return nested;
        }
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
