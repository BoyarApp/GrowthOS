# REST and remote MCP

Growth OS uses the official `mcp` Python SDK, pinned to the tested 1.29.x API.
The remote endpoint is `/mcp` using stateless Streamable HTTP with JSON
responses. REST and MCP call the same `Service.execute` implementation. A tool
is not a second, less restricted route into the workspace.

## Connect with a scoped API credential

Create a workspace using `/v1/auth/signup`, or provision one with the CLI.
Create a limited credential using `POST /v1/auth/keys`. Pass its value as
`Authorization: Bearer <credential>` when opening the MCP connection. Store the
key in the client secret store or environment, not a committed JSON file.

Recommended scopes:

| Use | Scopes |
| --- | --- |
| Reporting | `marketing:read` |
| Drafting, research, preview generation | `marketing:read marketing:write` |
| Approved execution | add `marketing:execute` |
| Subscription management | `billing:manage` |
| Workspace credentials and emergency controls | `tenant:manage` |

All keys belong to a server-side user/workspace membership. The caller cannot
switch workspaces by adding a header, `tenant_id` argument or a different
provider profile ID. Revoking a key or membership applies on the next request.

The `integrations/steward_mcp.py` example is an executable SDK client. It
discovers tools and reads the balance; it never publishes or sends messages.
It demonstrates the integration contract and does not claim that the existing
Steward repository has been modified.

## OAuth for compatible MCP hosts

Discovery endpoints:

- `/.well-known/oauth-authorization-server`
- `/.well-known/oauth-protected-resource/mcp`

The local authorization server supports authorization code with mandatory PKCE
S256 and opaque, resource-bound access tokens. Public clients may register exact
HTTPS redirects or loopback HTTP redirects at `/oauth/register`; registration
does not grant access. Every grant requires the user to sign in and explicitly
consent to that client and the displayed scopes. Wildcard redirects, fragments,
URL credentials, implicit flow, password grant and PKCE `plain` are rejected.

The resource value in authorization, code exchange and refresh requests is the
canonical `GROWTHOS_PUBLIC_BASE_URL` followed by `/mcp`. Missing or different
resource bindings fail. State is returned unchanged. The authorization response
also contains its issuer for mix-up protection. The client remains responsible
for checking its own state and issuer.

`POST /oauth/token` accepts URL-encoded forms. Access tokens last one hour.
Refresh tokens last 30 days and rotate on every successful refresh. Reuse of an
old refresh token revokes the whole grant family. Authorization codes last five
minutes and may only be exchanged once. `/oauth/revoke` revokes tokens without
revealing whether an unknown token exists.

Dynamic registration is supported for compatibility with SDK 1.x hosts.
Operators may instead pre-register clients with `register_oauth_client`, including
confidential clients using `client_secret_basic`. Private deployments should
limit public registration at the network boundary if they do not need it.

## Trusted external identity providers

Set `GROWTHOS_JWT_ISSUER`, `GROWTHOS_JWT_JWKS_URL`,
`GROWTHOS_JWT_AUDIENCE` and the allowed asymmetric signing algorithms. The
server verifies signature, issuer, expiry and audience. For MCP, the audience
must be the exact MCP resource URL. A generic VUMYO token is not automatically a
Growth OS token.

A local authenticated owner links a proven external subject using
`POST /v1/auth/identities` with an access token from the configured issuer. That
creates a server-owned subject-to-workspace mapping. The token's `tenant_id`
claim is ignored. The effective permissions are the intersection of the token's
scope and the active local membership. Removing the mapping or membership
immediately removes access. A shared login integration must issue or exchange a
token for the appropriate Growth OS audience.

## Durable operations

Research, AI generation, rendering and queued publications return a `job_id`.
Use `get_job_status` or `GET /v1/jobs/{id}` to retrieve the durable state. A lost
MCP connection does not stop a campaign. Reuse the original `idempotency_key`
when checking/retrying an uncertain command; do not generate a new key for the
same intended side effect.

This release does not claim the optional MCP Tasks extension. Ordinary job tools
work with hosts that do not implement it. A queued publication is not a
successful publication; inspect the final receipt. Human-reported manual posts
and payment test events stay distinguishable from provider-verified live data.

## Mounting and production

`build_mcp_app(runtime)` returns `(server, asgi_app)`. Mount the app at `/` after
other routes; the MCP endpoint inside it is already `/mcp`. The parent lifespan
must enter `server.session_manager.run()` exactly once. Do not create one
session manager and restart its lifecycle repeatedly.

Set explicit allowed hosts/origins and the public HTTPS URL. Configure a trusted
reverse proxy; never accept forwarded host/IP headers from arbitrary callers.
The SDK enforces origin/host checks and request size limits. Secret-bearing
routes use `Cache-Control: no-store`.

## References

- [Official SDK 1.x](https://py.sdk.modelcontextprotocol.io/v1/)
- [Authorization specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
- [MCP security practices](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices)
- [Optional Tasks extension](https://modelcontextprotocol.io/extensions/tasks/overview)

The executable SDK and protocol tests, rather than an unpinned documentation
snippet, define the transport version supported by this repository.
