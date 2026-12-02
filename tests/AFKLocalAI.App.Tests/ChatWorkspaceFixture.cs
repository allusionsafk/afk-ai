using AFKLocalAI.App;

internal static class ChatWorkspaceFixture
{
    internal static void Run(Action<string, bool> check)
    {
        var now = DateTimeOffset.UtcNow;
        var root = "http://127.0.0.1:3000/";
        var ready = new HomeModel(HomeKind.Ready, null, new(now, "model", root, false), now, "", false);
        check("chat opt-in is off on a normal launch", !CommandLineOptions.Parse([]).EmbeddedChat);
        check("chat launch option keeps other options", CommandLineOptions.Parse(["--embedded-chat", "--silent"]) is { EmbeddedChat: true, Silent: true });
        check("no target without proven readiness", ChatWorkspacePolicy.QualifiedOrigin(HomeModel.Initial, now) is null);
        check("late readiness expires before opening", ChatWorkspacePolicy.QualifiedOrigin(ready, now.AddMinutes(11)) is null);
        check("fresh ready returns the proven origin", ChatWorkspacePolicy.QualifiedOrigin(ready, now)?.AbsoluteUri == root);
        check("same-origin conversation can be restored",
            ChatWorkspacePolicy.AllowsNavigation(new(root), root + "c/fixture?view=chat"));
        foreach (var target in new[]
                 {
                     "http://localhost:3000/", "http://127.0.0.1:3001/", "https://127.0.0.1:3000/",
                     "http://user@127.0.0.1:3000/", "file:///C:/fixture", "data:text/html,fixture",
                     "javascript:void(0)", "http://127.0.0.1.example.invalid:3000/",
                 })
            check($"chat rejects navigation to {target}", !ChatWorkspacePolicy.AllowsNavigation(new(root), target));
        check("runtime status belongs to the same origin", ChatWorkspacePolicy.ConfigEndpoint(new(root)).AbsoluteUri == root + "api/config");
        check("local Socket.IO upgrade stays within the bound transport",
            ChatWorkspacePolicy.AllowsResource(new(root), "ws://127.0.0.1:3000/socket.io/") &&
            !ChatWorkspacePolicy.AllowsResource(new(root), "ws://127.0.0.1:3001/socket.io/") &&
            !ChatWorkspacePolicy.AllowsNavigation(new(root), "ws://127.0.0.1:3000/socket.io/"));
        check("readiness probe requires the Open WebUI status", ChatWorkspacePolicy.HasServiceStatus("""{"status":true,"version":"fixture"}"""));
        check("other local responses do not look ready",
            !ChatWorkspacePolicy.HasServiceStatus("""{"status":"true"}""") && !ChatWorkspacePolicy.HasServiceStatus("<html>"));
    }
}
