using System.ComponentModel;
using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace AFKLocalAI.App;

internal sealed record ChatServiceInstance(string Container, string Epoch)
{
    internal static ChatServiceInstance? Parse(string text)
    {
        try
        {
            using var json = JsonDocument.Parse(text);
            var root = json.RootElement;
            if (root.ValueKind != JsonValueKind.Object ||
                !root.TryGetProperty("container", out var container) || container.ValueKind != JsonValueKind.String ||
                !root.TryGetProperty("epoch", out var epoch) || epoch.ValueKind != JsonValueKind.String)
                return null;
            var id = container.GetString()!;
            var value = epoch.GetString()!;
            return Regex.IsMatch(id, @"\A[0-9a-f]{64}\z") &&
                Regex.IsMatch(value, @"\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:[0-9]{1,20}\z")
                ? new ChatServiceInstance(id, value) : null;
        }
        catch (JsonException) { return null; }
    }
}

/// <summary>The native process keeps this listener until the browser view closes.</summary>
internal sealed class ChatServiceTransport : IDisposable
{
    private static ReadOnlySpan<byte> Acknowledgement => "AFK-BOUND\n"u8;
    private readonly TcpListener _front = new(IPAddress.Loopback, 0) { ExclusiveAddressUse = true };
    private readonly CancellationTokenSource _stop = new();
    private readonly ProcessSpec _streamCommand;
    private int _connections;
    private int _invalidated;
    private int _disposed;

    internal ChatServiceInstance Instance { get; }
    internal Uri Origin { get; }
    internal bool Invalidated => Volatile.Read(ref _invalidated) != 0;
    internal event Action? Lost;

    internal ChatServiceTransport(ChatServiceInstance instance, ProcessSpec streamCommand)
    {
        Instance = instance;
        _streamCommand = streamCommand;
        try { _front.Start(16); }
        catch (SocketException)
        {
            _front.Stop();
            _stop.Dispose();
            throw;
        }
        Origin = new Uri($"http://127.0.0.1:{((IPEndPoint)_front.LocalEndpoint).Port}/");
        _ = AcceptAsync(_stop.Token);
    }

    private async Task AcceptAsync(CancellationToken stop)
    {
        try
        {
            while (!stop.IsCancellationRequested)
            {
                var peer = await _front.AcceptTcpClientAsync(stop).ConfigureAwait(false);
                if (Interlocked.Increment(ref _connections) <= 16)
                    _ = ForwardAsync(peer, stop);
                else
                {
                    Interlocked.Decrement(ref _connections);
                    peer.Dispose();
                }
            }
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested) { }
        catch (ObjectDisposedException) when (stop.IsCancellationRequested) { }
        catch (SocketException) when (stop.IsCancellationRequested) { }
        catch (SocketException) { Invalidate(); }
    }

    private async Task ForwardAsync(TcpClient peer, CancellationToken stop)
    {
        using var input = peer;
        var info = _streamCommand.CreateStartInfo();
        info.RedirectStandardInput = true;
        using var worker = new Process { StartInfo = info };
        bool acknowledged = false;
        try
        {
            if (stop.IsCancellationRequested || !worker.Start()) return;
            using var close = stop.Register(() =>
            {
                peer.Dispose();
                Kill(worker);
            });
            var upstream = worker.StandardOutput.BaseStream;
            var errors = worker.StandardError.BaseStream.CopyToAsync(Stream.Null, stop);
            using var handshake = CancellationTokenSource.CreateLinkedTokenSource(stop);
            handshake.CancelAfter(TimeSpan.FromSeconds(10));
            byte[] message = new byte[Acknowledgement.Length];
            await upstream.ReadExactlyAsync(message, handshake.Token).AsTask().WaitAsync(handshake.Token).ConfigureAwait(false);
            if (!message.AsSpan().SequenceEqual(Acknowledgement))
            {
                Invalidate();
                return;
            }

            acknowledged = true;
            using var socket = peer.GetStream();
            var upload = UploadAsync(socket, worker.StandardInput.BaseStream, stop);
            var download = upstream.CopyToAsync(socket, stop);
            // A completed or broken upload closes only the upstream write side.
            // Allow the complete response to drain before closing the client.
            try { await download.WaitAsync(stop).ConfigureAwait(false); }
            finally
            {
                peer.Dispose();
                Kill(worker);
                await IgnoreDisconnectAsync(upload).ConfigureAwait(false);
                await IgnoreDisconnectAsync(errors).ConfigureAwait(false);
            }
        }
        catch (Exception error) when (error is IOException or InvalidOperationException or SocketException or
            Win32Exception or OperationCanceledException)
        {
            if (!acknowledged && !stop.IsCancellationRequested) Invalidate();
        }
        finally
        {
            Kill(worker);
            Interlocked.Decrement(ref _connections);
        }
    }

    private static async Task UploadAsync(Stream from, Stream to, CancellationToken stop)
    {
        using (to) await from.CopyToAsync(to, stop).ConfigureAwait(false);
    }

    private static async Task IgnoreDisconnectAsync(Task task)
    {
        try { await task.ConfigureAwait(false); }
        catch (Exception error) when (error is IOException or ObjectDisposedException or OperationCanceledException) { }
    }

    private static void Kill(Process process)
    {
        try { if (!process.HasExited) process.Kill(entireProcessTree: true); }
        catch (Exception error) when (error is InvalidOperationException or Win32Exception or NotSupportedException) { }
    }

    private void Invalidate()
    {
        if (Interlocked.Exchange(ref _invalidated, 1) != 0 || Volatile.Read(ref _disposed) != 0) return;
        // Refuse any new stream while keeping the port reserved through teardown.
        _stop.Cancel();
        Lost?.Invoke();
    }

    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0) return;
        _stop.Cancel();
        _front.Stop();
    }
}
