# Embedded chat service identity

Embedded chat requires choosing Chat in this window for this session. Choosing Open in browser opens the existing qualified address. Once Windows accepts that address, the external browser controls navigation, cookies, and subsequent requests. The launch-time check cannot bind a tab to a particular Docker process.

## What the embedded route checks

The installed engine identifies the exact Compose-owned Open WebUI container and its pinned image. It reads the boot and process start identity of the pinned image's single Uvicorn server from Linux procfs. The native app owns an exclusive Windows loopback listener. Before forwarding any browser bytes, each stream rechecks container ownership and waits for a fresh acknowledgement from a helper inside that exact running generation. The helper connects directly to the server socket inside the container. HTTP status still measures availability and provides no identity evidence.

On refusal, the relay stops forwarding while retaining its listener until the browser view is closed. The app discards the old browser surface before releasing the address. It does not retry in-flight chat requests. A return to the same verified generation can retain its active view. A fresh generation gets a distinct InPrivate WebView2 profile. This separates cookies, local storage and other browsing state even when the two relay origins share a host. Existing external browser profiles and older embedded profiles are outside the new session. [WebView2 profiles](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/multi-profile-support) · [Cookie isolation and ports](https://datatracker.ietf.org/doc/html/rfc6265#section-8.5).

## Recovery and revocation

The browser profile is a client session. The Open WebUI database holds accounts and conversations. When a container restarts or is recreated with the same owned data volume, the user signs in again and recovers saved history from that volume. A partial answer can remain in the conversation according to Open WebUI's persistence behavior. AFK does not replay the interrupted turn.

The pinned Open WebUI sign-out endpoint clears its cookies and calls its token invalidator. Server-side invalidation for an individual JWT requires Redis and a valid token ID and expiry. AFK's shipped Compose stack has no Redis revocation store. Losing the transport or closing a private browser profile does not revoke an old upstream JWT. AFK neither extracts tokens nor modifies upstream authentication. A user can still use upstream sign-out normally. [Pinned sign-out implementation](https://github.com/open-webui/open-webui/blob/01f4282f1ffe0d6212f58d3afbeae21fffd0c4be/backend/open_webui/routers/auths.py#L860) · [Pinned revocation implementation](https://github.com/open-webui/open-webui/blob/01f4282f1ffe0d6212f58d3afbeae21fffd0c4be/backend/open_webui/utils/auth.py#L224).

## Threat boundary

The embedded route addresses accidental container replacement, a restarted service and an unrelated process on the published Windows address. Windows also refuses a second bind to the live private listener. This assumes the local Windows user, installed AFK files, Docker daemon, and pinned container are trusted. A malicious process with sufficient access under the same Windows account can interfere with the application or Docker. The relay does not create a sandbox against that process, and the local port is not an access-control secret. Keep the experimental route behind the opt-in until installer and normal launch qualification are complete.
