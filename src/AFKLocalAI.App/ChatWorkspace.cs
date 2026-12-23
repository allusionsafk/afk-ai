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
    private ChatServiceTransport? _transport;
    private CancellationTokenSource? _connection;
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

    internal void ShowIdentityUnavailable()
    {
        DetachView();
        ShowStatus("The chat service could not be verified. Reconnect or open chat in your browser.", canRetry: true);
    }

    internal void ShowChecking()
    {
        // A retained view may contain an authenticated conversation. Keep it out of
        // the interaction path until this visit has fresh readiness evidence.
        _viewport.Hide();
        ShowStatus("Checking local chat…", canRetry: false, canUseBrowser: false);
    }

    internal void CancelPendingConnection()
    {
        if (_connection is not { } connection) return;
        _connection = null;
        connection.Cancel();
        DetachView();
    }

    internal async Task<(string Status, string Code)> ConnectAsync(ChatServiceInstance instance,
        ProcessSpec streamCommand, CancellationToken cancellationToken)
    {
        if (_connection is null && _view is not null && _transport is { Invalidated: false } current &&
            current.Instance == instance)
        {
            _viewport.Show();
            ShowStatus("Local chat", canRetry: false);
            return ("presented", "RETAINED");
        }

        CancelPendingConnection();
        DetachView();
        _viewport.Show();
        ShowStatus("Opening local chat…", canRetry: false);
        using var attempt = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        _connection = attempt;
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(attempt.Token);
        timeout.CancelAfter(TimeSpan.FromSeconds(15));
        var deadline = timeout.Token;
        var initialNavigation = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);

        (string Status, string Code) Fail(string code, string message)
        {
            if (_connection != attempt || attempt.IsCancellationRequested) return ("cancelled", "VISIT_ENDED");
            DetachView();
            ShowStatus(message, canRetry: true);
            return ("failed", code);
        }

        try
        {
            deadline.ThrowIfCancellationRequested();
            using var identity = WindowsIdentity.GetCurrent();
            if (new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator))
            {
                return Fail("ELEVATED_PROCESS", "Embedded chat requires a standard launch. Use your browser to continue.");
            }
            var transport = _transport = new ChatServiceTransport(instance, streamCommand);
            var origin = Origin = transport.Origin;
            transport.Lost += () =>
            {
                initialNavigation.TrySetResult(false);
                if (IsHandleCreated && !IsDisposed)
                    BeginInvoke(() => { if (transport == _transport && _connection is null) ReportConnectionLoss(); });
            };
            var environment = await CoreWebView2Environment.CreateAsync(userDataFolder: _profileDirectory,
                options: new CoreWebView2EnvironmentOptions("--no-proxy-server --disable-background-networking"))
                .WaitAsync(deadline);
            deadline.ThrowIfCancellationRequested();
            var profile = environment.CreateCoreWebView2ControllerOptions();
            profile.IsInPrivateModeEnabled = true;
            profile.ProfileName = $"AFK-{Guid.NewGuid():N}";
            var view = _view = new WebView2 { Dock = DockStyle.Fill, AccessibleName = "Local conversation" };
            _viewport.Controls.Add(view);
            await view.EnsureCoreWebView2Async(environment, profile).WaitAsync(deadline);
            deadline.ThrowIfCancellationRequested();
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
                if (!ChatWorkspacePolicy.AllowsResource(origin, e.Request.Uri))
                    e.Response = environment.CreateWebResourceResponse(null, 403, "Blocked", "Content-Type: text/plain");
            };
            core.NavigationCompleted += (_, e) =>
            {
                if (view != _view) return;
                if (e.WebErrorStatus == CoreWebView2WebErrorStatus.OperationCanceled) return;
                bool loaded = e.IsSuccess && e.HttpStatusCode is >= 200 and < 400;
                if (!initialNavigation.TrySetResult(loaded) && !loaded) ScheduleConnectionLoss(view);
            };
            core.ProcessFailed += (_, e) =>
            {
                if (e.ProcessFailedKind is CoreWebView2ProcessFailedKind.BrowserProcessExited or CoreWebView2ProcessFailedKind.RenderProcessExited)
                {
                    if (!initialNavigation.TrySetResult(false)) ScheduleConnectionLoss(view);
                }
            };
            core.Navigate(origin.AbsoluteUri);
            if (!await initialNavigation.Task.WaitAsync(deadline) || transport.Invalidated)
            {
                return Fail("CHAT_NAVIGATION_FAILED", "Local chat could not load. Try reconnecting or open it in your browser.");
            }
            deadline.ThrowIfCancellationRequested();
            _viewport.Show();
            ShowStatus("Local chat", canRetry: false);
            return ("presented", "NAVIGATION_COMPLETED");
        }
        catch (OperationCanceledException) when (attempt.IsCancellationRequested)
        {
            if (_connection == attempt) DetachView();
            return ("cancelled", "VISIT_ENDED");
        }
        catch (OperationCanceledException)
        {
            return Fail("CHAT_OPEN_TIMEOUT", "Embedded chat took too long to open. Try reconnecting or use your browser.");
        }
        catch (Exception error) when (error is InvalidOperationException or IOException or UnauthorizedAccessException or
            System.Runtime.InteropServices.COMException or System.Net.Sockets.SocketException or
            DllNotFoundException or WebView2RuntimeNotFoundException)
        {
            var code = error is WebView2RuntimeNotFoundException or DllNotFoundException ? "WEBVIEW_RUNTIME_MISSING" : "WEBVIEW_FAILED";
            return Fail(code, "Embedded chat is unavailable. You can open it in your browser.");
        }
        finally { if (_connection == attempt) _connection = null; }
    }

    private void ScheduleConnectionLoss(WebView2 view)
    {
        if (IsHandleCreated && !IsDisposed)
            BeginInvoke(() => { if (view == _view) ReportConnectionLoss(); });
    }

    internal async Task CheckConnectionAsync(CancellationToken cancellationToken)
    {
        var activeView = _view;
        if (_connection is not null || activeView is null || Origin is not { } origin) return;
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
            _view = null;
            view.Dispose();
        }
        _transport?.Dispose();
        _transport = null;
        Origin = null;
        _failedProbes = 0;
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            CancelPendingConnection();
            DetachView();
        }
        base.Dispose(disposing);
    }
}
