# Deploy the school MCP server through Cloudflare Tunnel

This guide assumes an always-on Linux host running systemd, a domain managed in Cloudflare, and a ChatGPT workspace that allows custom MCP servers. The Python application and `cloudflared` run on the same host. ChatGPT connects to a stable HTTPS address, and the tunnel forwards requests to the application on loopback. The host needs outbound internet access. You can leave inbound port 8000 closed. [Cloudflare Tunnel setup](https://developers.cloudflare.com/tunnel/get-started/)

## 1. Start the MCP server locally

Choose an unused hostname in your Cloudflare zone. This guide uses `school-mcp.example.org`. Substitute your own hostname everywhere, including in the checks below.

1. Follow the [Linux installation steps](../README.md#install-on-an-always-on-linux-host). Run the application and install Playwright Chromium under the same service account. Fill in the school credentials in the private `.env` on the host.
2. Set `MCP_PUBLIC_URL=https://school-mcp.example.org/mcp` and `MOODLE_STATE_DIR=/var/lib/moodle-mcp`. Add a private `MCP_LOGIN_PASSWORD` with at least 16 characters. Keep the default MCP port of 8000 for the commands below.
3. Set `MCP_OAUTH_REDIRECT_URI=https://chatgpt.com/connector_platform_oauth_redirect`. OpenAI documents this stable callback for authorization servers that advertise RFC 9207 issuer identification and include the issuer in authorization responses. Use the exact production callback shown on the ChatGPT connection page if it displays a different one. OpenAI describes this stable callback in its [authentication guide](https://developers.openai.com/plugins/build/auth). Optionally set `MCP_OAUTH_CLIENT_SECRET` to a random value at least 32 characters long, then use the same value in ChatGPT's client settings. Keep the default `MCP_OAUTH_STATE_DIR` under `$MOODLE_STATE_DIR/.oauth`, or set it to a private persistent directory.
4. Install and enable the [moodle-mcp systemd unit](../README.md#run-behind-https) from the README. Skip the Caddy example when using this tunnel. Check the local service before configuring Cloudflare:

```sh
sudo systemctl is-active moodle-mcp
curl --fail --show-error --silent -H 'Host: school-mcp.example.org' \
  http://127.0.0.1:8000/.well-known/oauth-protected-resource/mcp
```

Expect `active` and a JSON document whose `resource` is your public MCP URL. The Host header matters because the application validates the public hostname even for local requests. The server also exposes authorization metadata at `/.well-known/oauth-authorization-server`; verify it in step 4.

## 2. Connect the host to Cloudflare

1. In the Cloudflare dashboard, open **Networking → Tunnels → Create Tunnel**. Give the tunnel a recognizable name such as `school-mcp`.
2. Select the Linux distribution and architecture of your host. On that host, follow the dashboard commands to install `cloudflared` and register it as a system service using the tunnel token. The token authorizes a connector to run this tunnel. Treat it as a secret and keep it out of the repository and ChatGPT configuration.
3. Run `sudo systemctl is-active cloudflared` and confirm the tunnel shows a connected connector in Cloudflare. If your firewall restricts outbound traffic, allow the tunnel connection to Cloudflare on port 7844. [Cloudflare setup and connector installation](https://developers.cloudflare.com/tunnel/get-started/)

## 3. Publish the hostname

Open the tunnel and select **Routes → Add route → Published application**. Enter these values and save the route. [Cloudflare routing guide](https://developers.cloudflare.com/tunnel/concepts/routing/)

| Field | Value for this example |
| --- | --- |
| Public hostname | `school-mcp.example.org` |
| Path | Leave empty so MCP, OAuth discovery, authorization, token exchange, and the login page reach the origin |
| Service type | HTTP |
| Service URL | `127.0.0.1:8000` (full address `http://127.0.0.1:8000`) |
| HTTP Host Header | Preserve the incoming public hostname, or set it explicitly to `school-mcp.example.org` |

Keep this hostname reachable by an ordinary HTTPS client. A Cloudflare Access login page or interactive browser challenge in front of it will interrupt ChatGPT's OAuth discovery. If you already protect other applications with Access, check whether a wildcard policy covers this hostname.

## 4. Verify from outside the host

Run these requests without credentials. The hostname must pass traffic to the origin without inserting an interactive access page.

```sh
curl -i https://school-mcp.example.org/.well-known/oauth-authorization-server
curl -i https://school-mcp.example.org/.well-known/oauth-protected-resource/mcp
curl -i -X POST https://school-mcp.example.org/mcp
```

| Request | Expected result |
| --- | --- |
| Authorization-server discovery | HTTP 200 JSON with an issuer, `/authorize` and `/token` URLs, RFC 9207 issuer identification, and authorization code plus PKCE support |
| Protected-resource discovery | HTTP 200 JSON with your full public MCP `resource` URL and the local authorization server issuer |
| MCP without a token | HTTP 401 and a `WWW-Authenticate: Bearer` header pointing to the public protected-resource discovery URL |

## 5. Connect ChatGPT

Add `https://school-mcp.example.org/mcp` as a custom MCP server in ChatGPT and choose **OAuth**. Select manual client credentials and enter client ID `chatgpt`. The configured stable ChatGPT callback is `https://chatgpt.com/connector_platform_oauth_redirect`; match it to the production callback shown in the connection management page. If you change the environment after the service starts, restart `moodle-mcp`. If configured, enter the same client secret in ChatGPT. Sign in on the server's `/login` page with `MCP_LOGIN_PASSWORD` and allow the requested read scopes. [ChatGPT setup in this repository](../README.md#set-up-oauth-for-chatgpt) · [OpenAI connection guide](https://developers.openai.com/plugins/deploy/connect-chatgpt)

Select the connection in a chat. Ask “List my Moodle courses” and then “What WebUntis homework is due this week?” The first request exercises the Moodle session and the second exercises WebUntis. An empty homework list can be a successful result.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Tunnel disconnected | Run `sudo journalctl -u cloudflared -n 50` and check outbound connectivity. |
| Public hostname returns 502 | Repeat the local discovery request from step 1. Verify the route uses HTTP and the port matches `MCP_PORT`. Inspect `sudo journalctl -u moodle-mcp -n 50`. |
| Origin rejects the Host header | Match the route's HTTP Host Header to the hostname in `MCP_PUBLIC_URL`. |
| Discovery returns HTML, a redirect, or 404 | Check the exact discovery path, the empty route path, and any Cloudflare Access or browser challenge rule covering the hostname. |
| ChatGPT does not start sign-in | Check `/.well-known/oauth-authorization-server` returns JSON and the advertised endpoint URLs use the public HTTPS hostname. |
| OAuth sign-in or tool calls fail | Check `MCP_OAUTH_REDIRECT_URI` matches the callback shown in ChatGPT and, if configured, the client secret matches. Restart the service after changes. |
| ChatGPT connects but Moodle requests a school login | Follow the [school session renewal steps](../README.md#first-login-and-expiry). |
| You change the MCP password | Restart the service. Existing OAuth tokens and grants are invalidated, so sign in again from ChatGPT. |
