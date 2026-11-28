# Steward, VUMYO and third-party integrations

Growth OS owns campaigns, billing/usage, credentials, jobs and evidence in its
own database. Clients invoke the service through REST or MCP. They do not read
the database or become a required background worker.

## Runnable clients

After starting the service, create a scoped credential using the authentication
API. Set `GROWTHOS_URL` and `GROWTHOS_TOKEN` in the local process environment.
Do not commit the token or include it in browser JavaScript.

```bash
python -m integrations.rest_example
python -m integrations.steward_mcp
```

The first reads the balance through REST; the second performs a real MCP
handshake, lists the available tools and reads the same balance. Both are
read-only examples. The accompanying integration tests exercise these client
contracts against the service's actual schemas and authorization layer.

## Python SDK

`integrations/growthos_client.py` provides an async client. For paid or external
operations, retain the chosen `idempotency_key` together with your own business
request. A network failure is not proof that the server rejected the request.
Retry only using the same key and payload; query the durable job/receipt before
creating another request. The SDK deliberately does not automatically retry
mutations.

```python
import os
from integrations.growthos_client import GrowthOSClient

async def inspect_business():
    async with GrowthOSClient(os.environ['GROWTHOS_URL'], os.environ['GROWTHOS_TOKEN']) as growth:
        balance = await growth.get_balance()
        campaigns = await growth.call('list_campaigns', {'limit': 20})
        return balance, campaigns
```

Generation and publishing tools return durable job IDs. `wait_for_job` polls
without holding an MCP conversation open. A timeout leaves the server job intact
and returns control through an exception carrying the job ID. Save that ID and
resume later. Inspect failed, cancelled and unknown outcomes rather than
assuming success.

## Steward

Configure Steward's MCP client to use the deployment's `/mcp` endpoint over
Streamable HTTP. It can use a scoped bearer key or the service's discovery-driven
OAuth flow. Do not require users to supply an AI provider key: managed generation
runs on the Growth OS worker; BYOK is optional.

Steward should display generated drafts, estimated credits, connection URLs,
approvals and final receipts. The server enforces tenant permissions even if a
model submits malicious arguments. Drafting and account connection alone do not
authorize public execution. A customer may explicitly authorize a bounded
autonomous campaign; the same approval is not repeatedly requested for each
already-covered action.

No Steward source repository was available to inspect in this implementation
workspace. The runnable official-SDK client establishes the protocol contract;
this document does not claim a live installed Steward integration.

## VUMYO / Laravel

`integrations/vumyo/GrowthClient.php` is a complete framework-independent PHP
cURL client. Use it from a Laravel service or job with the current business's
credential, loaded from a server-side encrypted integration record. An existing
VUMYO login does not by itself grant Growth OS access.

For shared identity, configure a trusted issuer/JWKS and issue tokens with the
Growth OS audience. The user links their verified external identity to an
existing Growth OS workspace. The server uses this membership mapping, not a
tenant ID passed by VUMYO. See `docs/mcp.md` for identity binding and OAuth.

Do not place a company-wide administrator credential in a multi-tenant frontend.
Both products may share authentication, but each service keeps its own tenant
authorization and business data.

## Minimal integration responsibilities

| Client responsibility | Growth OS responsibility |
| --- | --- |
| Select the user's authorized workspace credential | Resolve and enforce that workspace |
| Present social authorization and approval links | Validate ownership and approval digests |
| Persist idempotency keys and durable job IDs | Persist execution and receipts across disconnects |
| Display truthful result states | Separate queued, unknown, verified and reported outcomes |
| Store tokens securely and allow disconnect | Revoke credentials and stop unauthorized work |
| Handle a configuration-required response | Never fabricate live provider success |

MCP host compatibility, real provider OAuth and shared production SSO should be
tested with the deployed customer accounts. Local contract tests do not imply
those external accounts have already been connected.
