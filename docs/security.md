# Security boundaries

## Identity and tenant isolation

Local passwords use salted scrypt. Opaque API keys, OAuth authorization codes,
access tokens, refresh tokens and confidential-client secrets are stored only
as HMAC-SHA256 digests with an operator-controlled pepper. The full secret is
returned once. Rotate/revoke keys through the authenticated API. A key's scopes
cannot exceed the issuing credential's scopes.

Users have explicit workspace memberships. Every credential resolves to one
workspace; service commands check ownership of both the requested resource and
its referenced resources. The REST and MCP adapters share this service boundary.
Workers must recheck execution policy before external effects. Knowledge of a
UUID or provider account ID is never authorization.

External JWTs are accepted only from the configured issuer/JWKS with an allowed
asymmetric algorithm, audience and expiry. A verified subject additionally needs
a server-owned identity binding and active membership. No email claim or
model-supplied tenant claim automatically creates access.
JWKS are cached for five minutes; an unknown key ID cannot force repeated
outbound refreshes. The issuer should overlap old and new signing keys during
rotation for at least that cache lifetime.

## Authorization and approvals

Authentication and social OAuth connection are not campaign permission.
Publication approval binds the exact asset digest, destination, options and
schedule. Editing content invalidates unpublished approvals. Campaign autonomy
is explicit, bounded by allowed destinations and budget, and checked by the
service/worker. The workspace pause and global operator pause prevent further
external execution. Revoking a membership blocks that member's credentials.

The product does not promise to remove already published external content when
an internal job is cancelled. Unknown provider outcomes are reconciled before
any resend. Provider changes may require fresh customer authorization.

## OAuth controls

The local OAuth flow requires S256 PKCE, exact registered redirect URIs,
resource binding, one-time authorization codes, per-client consent, CSRF token
and same-origin submission. Cookies are HTTP-only, SameSite=Lax and secure on
HTTPS. The consent page forbids embedding and external resources. Rotating
refresh tokens detect reuse and revoke the associated grant family. Tokens are
never passed through to upstream publishing or AI services.

Registration, login, authorization and token exchange have persistent rate
limits. Production ingress should also impose request-size, connection and
abuse limits. HTTP headers from an untrusted proxy must not override the client
address used for rate limiting.

## Untrusted content and credentials

Fetched pages, feeds, generated content and customer files are data. They cannot
create permissions, elevate scopes, change cost ceilings, select a different
tenant, issue shell commands or authorize external messages. Research workers
must enforce bounded fetches and network target validation. Generated web
assets use restricted templates instead of executing arbitrary model code.

BYOK and provider credentials are encrypted server-side. Audit logs record
identity, action, entity and correlation data rather than raw request bodies.
Error responses must not echo upstream credentials, invalid tokens or rejected
secret fields. Export omits credentials. Public asset access uses scoped tokens.

Public HTML runs under a CSP sandbox with scripts and forms permitted, but without
same-origin privileges. Calculators can run locally while remaining unable to
read the private portal's session storage. The portal itself forbids embedding;
logout revokes the active local credential and removes its private previews.

## Recipient consent

A form checkbox or an owner-visible enrollment link cannot confirm ownership of
an email address. A recipient enrollment request sends a separate one-hour,
single-use challenge through configured SMTP. Only the digest is stored, and the
verification secret is never returned to the API caller. Opening a link alone
does not subscribe the address; the recipient explicitly confirms on the page.

Missing or disabled SMTP leaves consent pending. Imported leads do not trigger
email automatically. Verification requests have recipient, workspace and public
source rate limits. Unsubscribing suppresses the recipient and revokes outstanding
verification challenges. Only fresh mailbox proof can restore consent; a sender
cannot overwrite suppression through the marketing API.

## Financial and external evidence

Credits are reserved transactionally and settled or released once. Subscription
and payment claims come from verified provider events. A client-submitted
analytics event cannot create verified revenue or unlock paid entitlements.
Test payments, manual publication confirmation and estimates are labeled as
such. The $1,000/30-day target is an experiment, not a guarantee or preexisting
result.

## Operator checklist

Use PostgreSQL, random independent signing/encryption secrets, HTTPS, explicit
host/origin allowlists, encrypted backups and least-privilege database accounts.
Keep secrets outside source control and local example files. Disable self-service
signup for private deployments. Configure external actions intentionally and
verify the provider account before enabling them. Run the tenant-isolation,
approval, webhook, quota, OAuth replay and recovery tests before rollout.

Live OAuth, payment acceptance, social provider reliability and model quality
require real operator accounts; automated fixture tests are not evidence of
those outcomes.
