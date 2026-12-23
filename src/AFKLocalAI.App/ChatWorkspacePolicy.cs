using System.Text.Json;

namespace AFKLocalAI.App;

public static class ChatWorkspacePolicy
{
    public static Uri? QualifiedOrigin(HomeModel model, DateTimeOffset now) =>
        ChatGate.CanOpen(model, now) ? new Uri(model.Qualified!.ChatUrl) : null;

    public static bool AllowsNavigation(Uri origin, string? target) =>
        Uri.TryCreate(target, UriKind.Absolute, out var uri) &&
        uri.Scheme == origin.Scheme && uri.Host == origin.Host &&
        uri.Port == origin.Port && uri.UserInfo.Length == 0;

    public static Uri ConfigEndpoint(Uri origin) => new(origin, "api/config");

    public static bool AllowsResource(Uri origin, string? target) =>
        AllowsNavigation(origin, target) ||
        (Uri.TryCreate(target, UriKind.Absolute, out var uri) && origin.Scheme == "http" &&
         uri.Scheme == "ws" && uri.Host == origin.Host && uri.Port == origin.Port && uri.UserInfo.Length == 0);

    public static bool HasServiceStatus(string body)
    {
        try
        {
            using var json = JsonDocument.Parse(body);
            return json.RootElement.ValueKind == JsonValueKind.Object &&
                   json.RootElement.TryGetProperty("status", out var status) && status.ValueKind == JsonValueKind.True;
        }
        catch (JsonException) { return false; }
    }
}
