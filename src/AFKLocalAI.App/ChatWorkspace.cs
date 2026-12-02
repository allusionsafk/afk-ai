using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using System.Security.Principal;

namespace AFKLocalAI.App;

internal sealed class ChatWorkspace : UserControl
{
    private static readonly HttpClient ProbeClient = new(new HttpClientHandler
    {
        AllowAutoRedirect = false, UseProxy = false, UseCookies = false
    }) { Timeout = TimeSpan.FromSeconds(4), MaxResponseContentBufferSize = 64 * 1024 };

    private readonly Panel _viewport = new() { Dock = DockStyle.Fill, BackColor = Theme.Surface };
    private readonly Label _status = new() { AutoSize = true, ForeColor = Theme.SecondaryText, MaximumSize = new Size(350, 0),
        AccessibleRole = AccessibleRole.StaticText };
    private readonly Button _retry = Theme.Button("Reconnect");
    private readonly Button _browser = Theme.Button("Open in browser");
    private readonly string _profileDirectory;
    private WebView2? _view;
    private Uri? _savedRoute;
    private bool _connecting;
    private int _failedProbes;
    internal Uri? Origin { get; private set; }

    internal event Action? ReconnectRequested;
    internal event Action? BrowserRequested;
    internal event Action? ConnectionLost;

    internal ChatWorkspace(string dataRoot)
    {
        _profileDirectory = Path.Combine(dataRoot, "Chat", "WebView2");
        Dock = DockStyle.Fill;
        BackColor = Theme.Background;
        AccessibleName = "Chat workspace";

        var heading = new Label { Text = "Chat", Font = Theme.Display(24, FontStyle.Bold), AutoSize = true };
        _status.Font = Theme.Font(10);
        _status.Margin = new Padding(0, 1, 0, 0);
        var title = new FlowLayoutPanel
        {
            AutoSize = true, Dock = DockStyle.Fill, WrapContents = false,
            FlowDirection = FlowDirection.TopDown, Margin = new Padding(0, 0, 8, 12)
        };
        title.Controls.Add(heading);
        title.Controls.Add(_status);
        var actions = new FlowLayoutPanel
        {
            AutoSize = true, Dock = DockStyle.Fill, WrapContents = false,
            FlowDirection = FlowDirection.RightToLeft, Margin = new Padding(0)
        };
        _browser.Margin = new Padding(0);
        _retry.Margin = new Padding(0, 0, 8, 0);
        actions.Controls.Add(_browser);
        actions.Controls.Add(_retry);
        var header = new TableLayoutPanel { Dock = DockStyle.Top, AutoSize = true, ColumnCount = 2, Margin = new Padding(0) };
        header.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        header.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        header.Controls.Add(title, 0, 0);
        header.Controls.Add(actions, 1, 0);
        Controls.Add(_viewport);
        Controls.Add(header);
        _retry.Click += (_, _) => ReconnectRequested?.Invoke();
        _browser.Click += (_, _) => BrowserRequested?.Invoke();
        ShowStatus("Waiting for local chat", canRetry: true);
    }

    internal void ShowStatus(string text, bool canRetry, bool canUseBrowser = true)
    {
        _status.Text = text;
        _retry.Visible = canRetry;
        _browser.Enabled = canUseBrowser;
    }

    internal void ShowUnavailable()
    {
        DetachView();
        ShowStatus("Chat is unavailable. Check Home for service status.", canRetry: true);
    }

    internal void ShowChecking()
    {
        // A retained view may contain an authenticated conversation. Keep it out of
        // the interaction path until this visit has fresh readiness evidence.
        _viewport.Hide();
        ShowStatus("Checking local chat…", canRetry: false, canUseBrowser: false);
    }

    internal async Task ConnectAsync(Uri origin, CancellationToken cancellationToken)
    {
        _viewport.Show();
        if (_view is not null && Origin == origin)
        {
            ShowStatus("Local chat", canRetry: false);
            return;
        }

        DetachView();
        Origin = origin;
        _connecting = true;
        ShowStatus("Opening local chat…", canRetry: false);
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(TimeSpan.FromSeconds(15));
        try
        {
            using var identity = WindowsIdentity.GetCurrent();
            if (new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator))
            {
                ShowStatus("Embedded chat requires a standard launch. Use your browser to continue.", canRetry: true);
                return;
            }
            var environment = await CoreWebView2Environment.CreateAsync(userDataFolder: _profileDirectory,
                options: new CoreWebView2EnvironmentOptions("--no-proxy-server --disable-background-networking"))
                .WaitAsync(timeout.Token);
            var view = _view = new WebView2 { Dock = DockStyle.Fill, AccessibleName = "Local conversation" };
            _viewport.Controls.Add(view);
            await view.EnsureCoreWebView2Async(environment).WaitAsync(timeout.Token);
            var core = view.CoreWebView2;
            core.Settings.AreHostObjectsAllowed = false;
            core.Settings.IsWebMessageEnabled = false;
            core.Settings.AreDevToolsEnabled = false;
            core.Settings.AreDefaultScriptDialogsEnabled = false;
            core.NavigationStarting += (_, e) => e.Cancel = !ChatWorkspacePolicy.AllowsNavigation(origin, e.Uri);
            core.FrameNavigationStarting += (_, e) => e.Cancel = !ChatWorkspacePolicy.AllowsNavigation(origin, e.Uri);
            core.NewWindowRequested += (_, e) => e.Handled = true;
            core.LaunchingExternalUriScheme += (_, e) => e.Cancel = true;
            core.DownloadStarting += (_, e) =>
            {
                e.Cancel = e.Handled = true;
                ShowStatus("Use Open in browser to save files.", canRetry: false);
            };
            core.PermissionRequested += (_, e) =>
            {
                e.State = CoreWebView2PermissionState.Deny;
                e.SavesInProfile = false;
            };
            core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All, CoreWebView2WebResourceRequestSourceKinds.All);
            core.WebResourceRequested += (_, e) =>
            {
                if (!ChatWorkspacePolicy.AllowsNavigation(origin, e.Request.Uri))
                    e.Response = environment.CreateWebResourceResponse(null, 403, "Blocked", "Content-Type: text/plain");
            };
            core.NavigationCompleted += (_, e) =>
            {
                if (view != _view) return;
                if (e.IsSuccess) ShowStatus("Local chat", canRetry: false);
                else if (e.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled)
                    BeginInvoke(() => { if (view == _view) ReportConnectionLoss(); });
            };
            core.ProcessFailed += (_, e) =>
            {
                if (e.ProcessFailedKind is CoreWebView2ProcessFailedKind.BrowserProcessExited or CoreWebView2ProcessFailedKind.RenderProcessExited)
                    BeginInvoke(() => { if (view == _view) ReportConnectionLoss(); });
            };
            var target = ChatWorkspacePolicy.AllowsNavigation(origin, _savedRoute?.AbsoluteUri) ? _savedRoute! : origin;
            core.Navigate(target.AbsoluteUri);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested) { }
        catch (Exception error) when (error is InvalidOperationException or IOException or UnauthorizedAccessException or
            System.Runtime.InteropServices.COMException or OperationCanceledException or DllNotFoundException or WebView2RuntimeNotFoundException)
        {
            DetachView();
            ShowStatus("Embedded chat is unavailable. You can open it in your browser.", canRetry: true);
        }
        finally { _connecting = false; }
    }

    internal async Task CheckConnectionAsync(CancellationToken cancellationToken)
    {
        var activeView = _view;
        if (_connecting || activeView is null || Origin is not { } origin) return;
        bool ready;
        try
        {
            using var response = await ProbeClient.GetAsync(ChatWorkspacePolicy.ConfigEndpoint(origin), cancellationToken);
            ready = response.IsSuccessStatusCode && ChatWorkspacePolicy.HasServiceStatus(await response.Content.ReadAsStringAsync(cancellationToken));
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested) { return; }
        catch (Exception error) when (error is HttpRequestException or OperationCanceledException) { ready = false; }
        if (activeView != _view || IsDisposed || cancellationToken.IsCancellationRequested) return;
        _failedProbes = ready ? 0 : _failedProbes + 1;
        if (_failedProbes >= 2) ReportConnectionLoss();
    }

    private void ReportConnectionLoss()
    {
        DetachView();
        ShowStatus("Local chat disconnected. Reconnect when it is ready.", canRetry: true);
        ConnectionLost?.Invoke();
    }

    private void DetachView()
    {
        if (_view is { } view)
        {
            if (Origin is { } origin && ChatWorkspacePolicy.AllowsNavigation(origin, view.Source?.AbsoluteUri))
                _savedRoute = view.Source;
            _view = null;
            view.Dispose();
        }
        Origin = null;
        _failedProbes = 0;
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing) DetachView();
        base.Dispose(disposing);
    }
}
