using System.Drawing.Drawing2D;

namespace AFKLocalAI.App;

public sealed partial class MainForm
{
    private readonly WorkspaceArt _homeArt = new("local-compute");
    private readonly WorkspaceArt _chatArt = new("local-chat");
    private readonly Label _chatFeedback = Copy("", 10, true);
    private readonly Label _reportStatus = Copy("", 10, true);

    // Static artwork is bundled with the executable. No network, file lookup or decoder plug-in.
    private sealed class WorkspaceArt : Control
    {
        private readonly Bitmap _scene;
        public WorkspaceArt(string scene)
        {
            using var source = typeof(MainForm).Assembly.GetManifestResourceStream($"AFKLocalAI.App.Assets.{scene}.png")
                ?? throw new InvalidOperationException("Missing workspace illustration.");
            using var loaded = new Bitmap(source);
            _scene = new Bitmap(loaded);
            Margin = new Padding(0, 0, 0, 20);
            AccessibleRole = AccessibleRole.Graphic;
            AccessibleName = scene == "local-compute" ? "A desktop computer with a sprouting processor" : "A laptop showing a conversation beside a plant";
            DoubleBuffered = true;
            SetStyle(ControlStyles.ResizeRedraw, true);
        }
        protected override void OnPaint(PaintEventArgs e)
        {
            e.Graphics.InterpolationMode = InterpolationMode.HighQualityBicubic;
            e.Graphics.DrawImage(_scene, ClientRectangle);
        }
        protected override void Dispose(bool disposing)
        {
            if (disposing) _scene.Dispose();
            base.Dispose(disposing);
        }
    }

    private void FitHome()
    {
        var w = Math.Max(1, _content.ClientSize.Width - _content.Padding.Horizontal - LogicalToDeviceUnits(12));
        _homeArt.Size = new Size(w, w * 168 / 900);
        _homeArt.Visible = !_homeDetailsExpanded && _content.ClientSize.Height >= LogicalToDeviceUnits(560);
        foreach (var label in new[] { _homeHeadline, _homeDetail, _homeModel, _homeUpdated })
            label.MaximumSize = new Size(w, 0);
    }

    private bool _confirmedExit;
    private bool _checkingSetup;
    private bool _chatOptIn;
    private string? _reportFile;
    private TaskCompletionSource<bool>? _question;

    private static Label Copy(string text, float size = 11, bool bold = false) => new()
    {
        Text = text, UseMnemonic = false, AutoSize = true, MaximumSize = new Size(630, 0),
        Font = Theme.Font(size, bold ? FontStyle.Bold : FontStyle.Regular),
        ForeColor = bold ? Theme.PrimaryText : Theme.SecondaryText,
        Margin = new Padding(0, 0, 0, 12)
    };

    private static Label Section(string name) => new()
    {
        Text = name, AutoSize = true, UseMnemonic = false, Font = Theme.Font(9, FontStyle.Bold),
        ForeColor = Theme.MutedText, Margin = new Padding(2, 0, 0, 12)
    };

    private FlowLayoutPanel Page(Screen screen, string section, string title)
    {
        CancelUtilityOperation();
        _screen = screen;
        _refreshTimer.Stop();
        UpdateNavigation();
        AcceptButton = null;
        _content.Controls.Clear();
        SetPagePadding(home: true);
        var page = new FlowLayoutPanel
        {
            FlowDirection = FlowDirection.TopDown, WrapContents = false, Dock = DockStyle.Fill,
            AutoScroll = true, AccessibleName = title
        };
        page.Controls.Add(Section(section));
        page.Controls.Add(Copy(title, 25, true));
        page.Resize += (_, _) =>
        {
            foreach (var label in page.Controls.OfType<Label>())
                label.MaximumSize = new Size(Math.Max(1, page.ClientSize.Width - LogicalToDeviceUnits(32)), 0);
        };
        _content.Controls.Add(page);
        return page;
    }

    private static Button Choice(string label, Action action, bool primary = false)
    {
        var button = Theme.Button(label, primary);
        button.Margin = new Padding(0, 2, 10, 14);
        button.Click += (_, _) => action();
        return button;
    }

    private void ShowChatChoice()
    {
        var page = Page(Screen.Chat, "WORKSPACE   /   CHAT", "Where would you like to chat?");
        void ResizeArt()
        {
            var width = Math.Max(1, page.ClientSize.Width - LogicalToDeviceUnits(24));
            _chatArt.Size = new Size(width, width * 168 / 900);
            _chatArt.Visible = page.Height > LogicalToDeviceUnits(545);
        }
        page.Resize += (_, _) => ResizeArt();
        ResizeArt();
        page.Controls.Add(_chatArt);
        page.Controls.SetChildIndex(_chatArt, 0);
        _chatFeedback.Text = "Your first local account controls chat on this PC. Create it yourself.";
        _chatFeedback.Visible = _home.Qualified?.OnboardingRequired == true;
        page.Controls.Add(_chatFeedback);
        page.Controls.Add(Copy("Keep your conversation here as you move between models and settings. AFK AI checks your local service before connecting."));
        page.Controls.Add(Copy("In this window", 14, true));
        page.Controls.Add(Copy("Preview · You may need to sign in to your local chat account again. This choice lasts until you quit AFK AI."));
        page.Controls.Add(Choice("Chat in this window", () =>
        {
            _chatOptIn = true;
            Guard(OpenChatAsync);
        }, true));
        page.Controls.Add(Copy("In your browser", 14, true));
        page.Controls.Add(Copy("Use your existing browser session for downloads or if this PC cannot open the built-in view."));
        page.Controls.Add(Choice("Open in browser", () => Guard(OpenChatInBrowserAsync)));
    }

    private void ShowHelp()
    {
        var page = Page(Screen.Help, "SUPPORT   /   THIS PC", "Help & data");
        page.Controls.Add(Copy("Start with a check. AFK AI will show what needs attention before you change anything."));
        page.Controls.Add(Choice("Check this PC", () => _navigation[Screen.Setup].PerformClick(), true));
        page.Controls.Add(Copy("Support report", 14, true));
        page.Controls.Add(Copy("Save a report of the installation and service status on this PC. Chats, prompts and credentials are excluded. Nothing is sent automatically."));
        _reportStatus.Visible = false;
        page.Controls.Add(_reportStatus);
        page.Controls.Add(Choice("Create local report", () => Guard(OpenDiagnosticsAsync)));
        if (_reportFile is { } file && File.Exists(file))
        {
            page.Controls.Add(Copy("Saved on this PC  ·  " + Path.GetFileName(file), 10, true));
            page.Controls.Add(Choice("Review report", () => ShowDocument("Local report", file)));
        }
        page.Controls.Add(Copy("Files and support", 14, true));
        page.Controls.Add(Copy("AFK AI stores its settings and reports here. Review any report before sharing it."));
        page.Controls.Add(Copy(_paths.DataRoot, 9));
        page.Controls.Add(Choice("Open folder in Explorer", () => Guard(() => OpenPath(_paths.DataRoot))));
        page.Controls.Add(Choice("Support website ↗", () => Guard(() => OpenExternal(_product.SupportUrl))));
    }

    private void ShowDocument(string title, string path)
    {
        var back = _screen == Screen.Help ? (Action)ShowHelp : ShowAbout;
        var page = Page(_screen, "LOCAL FILE", title);
        page.Controls.Add(Choice("Back", back));
        try
        {
            using var reader = File.OpenText(path);
            var chars = new char[256 * 1024];
            var length = reader.ReadBlock(chars, 0, chars.Length);
            if (!reader.EndOfStream) page.Controls.Add(Copy("Preview limited to the first 256K characters."));
            var preview = new TextBox { Multiline = true, ReadOnly = true, WordWrap = true,
                ScrollBars = ScrollBars.Vertical, BackColor = Theme.Surface, Font = Theme.Mono(10),
                Text = new string(chars, 0, length), AccessibleName = title, BorderStyle = BorderStyle.FixedSingle };
            void Fit()
            {
                preview.Size = new Size(Math.Max(100, page.ClientSize.Width - LogicalToDeviceUnits(32)),
                    Math.Max(150, page.ClientSize.Height - LogicalToDeviceUnits(205)));
            }
            page.Resize += (_, _) => Fit();
            Fit();
            page.Controls.Add(preview);
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException)
        {
            page.Controls.Add(Copy("This file could not be read. Go back and try again."));
        }
    }

    // Keep the originating page and its state while asking a question. Escape and Enter both default to safety.
    private async Task<bool> AskAsync(string title, string detail, string confirm)
    {
        if (_question is not null || IsDisposed) return false;
        var pending = _question = new(TaskCreationOptions.RunContinuationsAsynchronously);
        var shell = Controls[0];
        var previous = AcceptButton;
        var waiting = UseWaitCursor;
        UseWaitCursor = false;
        using var prompt = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown,
            WrapContents = false, AutoScroll = true, Padding = new Padding(LogicalToDeviceUnits(48)),
            BackColor = Theme.Background, AccessibleName = title };
        prompt.Controls.Add(Section("AFK AI   /   CONFIRM"));
        prompt.Controls.Add(Copy(title, 24, true));
        prompt.Controls.Add(Copy(detail));
        var cancel = Choice("Go back", () => pending.TrySetResult(false));
        prompt.Controls.Add(cancel);
        prompt.Controls.Add(Choice(confirm, () => pending.TrySetResult(true), true));
        Controls.Add(prompt);
        prompt.BringToFront();
        shell.Enabled = false;
        shell.Visible = false;
        AcceptButton = null;
        cancel.Focus();
        try { return await pending.Task && !_lifetime.IsCancellationRequested; }
        finally
        {
            _question = null;
            if (!IsDisposed)
            {
                Controls.Remove(prompt);
                UseWaitCursor = waiting && IsBusy;
                shell.Visible = true;
                shell.Enabled = true;
                AcceptButton = previous is Control action && action.FindForm() == this ? previous : null;
                shell.SelectNextControl(null, true, true, true, false);
            }
        }
    }

    protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
    {
        if (_question is not null && keyData == Keys.Escape) { _question.TrySetResult(false); return true; }
        if (_question is null && keyData == Keys.F1 && !IsBusy && !_checkingSetup) { ShowHelp(); return true; }
        return base.ProcessCmdKey(ref msg, keyData);
    }
}
