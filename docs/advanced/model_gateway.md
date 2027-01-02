# Centralized model gateway (Phase 4.1)

Sterion 0.4.0 adds an opt-in, centrally hosted text-chat gateway. Unlike local
enterprise budgets, this service shares one persistent reservation ledger
across authenticated developers and client restarts. It is a pilot
foundation, **not a deployed or certified enterprise control**.

## Trust boundary

Run the gateway under a separate service identity on an administrator-owned
Linux host. Developers receive individual opaque gateway tokens, **never
Azure provider keys**. The gateway alone holds the Azure deployment, API
version, key and routing policy. Developer workstations should be prevented
from accessing provider endpoints directly through organizational network,
identity and resource policies. Local environment variables and source code
can still be modified by a developer, so client-side gateway mode is not
an enforceable network security boundary.

```text
Sterion text-based workflow -- HTTPS + developer token --> Gateway
                                                          |--> Private SQLite ledger
                                                          |--> Approved Azure OpenAI deployment
```

Only the restricted non-streaming text-chat endpoint is implemented. Tool
calls, images, Responses API, arbitrary request options, provider routing,
streaming, direct provider fallback and automatic transport retries are not
supported. The Phase 3 workflow and human approval gates remain unchanged.

## Administrator configuration

Create an administrator-managed JSON policy file, separate from the repository
and the private ledger directory. The gateway reloads this policy on each
request; atomically replace the file for changes and token revocation.
An in-flight request may finish under its original policy.

Example (illustrative rates and placeholder digest; **not live Azure pricing
or a usable credential**):

```json
{
  "monthly_budget_micros_eur": 100000000,
  "models": {
    "java": {
      "endpoint": "https://example.openai.azure.com",
      "deployment": "approved-java-deployment",
      "api_version": "ADMIN-APPROVED-VERSION",
      "credential_env": "AZURE_OPENAI_API_KEY",
      "max_input_bytes": 16000,
      "input_token_reserve": 18048,
      "max_output_tokens": 2048,
      "input_micros_per_token": 2,
      "output_micros_per_token": 8
    }
  },
  "developers": {
    "developer01": {
      "token_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
      "models": ["java"],
      "monthly_calls": 200,
      "monthly_tokens": 1000000
    }
  }
}
```

Provision a unique randomly generated token (at least 32 cryptographically
random bytes, URL-safe base64 without padding) per developer using an
approved secret provisioning mechanism. Store its SHA-256 hex digest in the
policy, and share the raw token only through an approved secret channel.
Never commit keys, token digests, real endpoints or the ledger. The server
compares digests in constant time and derives identity from the authenticated
token, not from the submitted JSON. Revocation removes the developer/token
or replaces its digest. Keep developer identifiers stable across rotations.

Set the Azure key in the service's secret environment using the configured
credential variable. Policy loading rejects duplicate fields, unknown
options, invalid HTTPS endpoints, invalid limits and duplicate digests.

The bundled WSGI CLI binds **only to loopback**, for local integration:

```bash
sterion-gateway /absolute/admin/policy.json /absolute/private/ledger.db --port 8765
```

Create the ledger parent directory with mode 0700 and service ownership
first. The SQLite file is created with mode 0600 on POSIX. Use a durable
local volume, protect backups and never place it in a developer workspace.
For deployment use a production WSGI server loading
`sterion_agent.gateway.server:application_factory()`, with
`STERION_SERVER_POLICY`, `STERION_SERVER_LEDGER` and a private
`STERION_GLOBAL_CONFIG_DIR` set by the administrator. Put it behind a
TLS reverse proxy with request size, time, concurrency and rate limits;
disable body, header and credential logging. The built-in development
server is not a production listener. Multiple processes sharing **one**
SQLite database on one host coordinate through transactions; separate
replicas with separate databases do not enforce a shared budget.

## Developer configuration

Set these variables using your approved configuration/secret mechanism:

```text
STERION_ENTERPRISE_MODE=true
STERION_GATEWAY_REQUIRED=true
STERION_GATEWAY_URL=https://gateway.example.internal
STERION_GATEWAY_TOKEN=<issued-developer-token>
```

Use the text-based preset with an explicit model adapter and context window:

```bash
sterion -c sterion_textbased.yaml -c model.context_window=3000 \
  --model-class gateway --model gateway/java --agent-class workflow \
  -t "Update the Java service and its unit tests"
```

Choose a context window consistent with the server's byte and token bounds;
UTF-8 bytes and model tokens differ. The adapter rejects client-supplied
provider options or credentials and does not fall back to direct calls on
gateway errors. HTTPS is required for remote gateway URLs; HTTP loopback
is permitted solely for local integration. All the existing enterprise
workspace, command, sandbox and approval requirements still apply.
The client-side USD cost counter displays zero for gateway requests;
centrally configured EUR estimates in the ledger are the budget authority.
Do not use local USD counters to infer gateway consumption.

## Budget and audit

The server policy caps the shared monthly configured estimate at
100,000,000 micro-EUR (€100). Each request reserves its configured maximum
input and output token counts at integer micro-EUR rates before contacting
Azure. A serialized SQLite transaction checks the shared monthly amount,
individual monthly call and token quotas, and any accounting lock.
Reservations count immediately, including concurrent calls, process restarts
and interrupted requests. Usage returned by Azure settles the reservation
against the configured rates. Missing or excessive usage retains or records
the charge and locks further requests until administrative reconciliation.
There are no automatic retries or automatic unlocks. Pending reservations
left by a process crash remain charged for their UTC request-start month.

The input reservation must cover the JSON byte bound plus a fixed chat
overhead margin; this is conservative but does not prove token counts for
every model/tokenizer. The output ceiling is supplied to the provider.
The gateway checks reported usage against both reservations. Prices, model
tokenization, Azure billing, FX rates, taxes, and requests crossing calendar
months can differ from estimates. Reserve headroom below the €100 Azure
sandbox allocation; Azure budgets, resource quotas and reconciliation
against actual billing remain required. This is an estimated-spend control,
not a guarantee that an Azure invoice cannot exceed €100.

The `requests` and `events` tables record developer identifiers, approved
aliases, UTC month, request ID, reservation/settled usage, estimated micro-EUR
cost and outcomes. They do not store request content, responses or raw tokens.
Request content is redacted before provider transport and responses before
return, on a best-effort basis. Logs must be restricted to administrators.
The ledger is not tamper-proof against the server administrator; forward
metadata to a centrally managed audit system for retention and integrity.

Reconciliation, lock recovery, identity-provider integration, Azure network
policy and billing/usage telemetry are operational follow-up work. Do not
delete the ledger or clear locks to reset spend. A real pilot requires
administrator-approved deployment, independent security review and live
Azure acceptance; the automated suite uses a synthetic provider only.
