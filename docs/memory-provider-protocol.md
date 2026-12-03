# Memory provider protocol

**Contract version: 1.**

Agent memory in Otari is kept by a **memory provider**. Otari ships one, its own
built-in memory, and a deployment can connect another: a service a company runs
that implements this contract. Any company can implement it, and Otari connects
with no code of its own for that company. This document specifies the contract
between Otari and such a service.

The contract has two bindings. The HTTP/JSON binding is described by OpenAPI. The
[MCP binding](#mcp-binding) carries the same operations, with the same
semantics, as tools of an MCP server, for a provider that already is one. The
HTTP binding's machine-readable form is
[`public/memory-provider-openapi.yaml`](public/memory-provider-openapi.yaml),
which an implementer can generate a server stub or a client from. The two are
normative in different registers: the OpenAPI document is normative for shapes,
paths and status codes; this document is normative for the semantics a schema
cannot carry, such as who decides what, tenancy, idempotency, how errors map and
how the contract may grow. `tests/unit/test_memory_provider_contract.py` fails
when they disagree, and `scripts/check_memory_provider_conformance.py` checks a
running service against both.

The `any-memory` library in this repository speaks the HTTP binding as the
`otari-protocol` provider and the MCP binding as the `mcp` provider, and also
holds an adapter for EverOS, a memory service that implements neither. Its README
says how to call each.

## Roles

| Role | Who | Responsibility |
|---|---|---|
| Client | Otari | Authenticates the caller, applies the workspace's policy, screens what is written, calls the provider, meters the call |
| Provider | A service implementing this contract | Stores what it is sent, finds it again, forgets it, and keeps each workspace apart |

The provider does not decide who may remember or recall. Otari resolves that,
for every level (deployment, organization, workspace, member, key and request),
before it calls, and sends only calls it already authorized. In turn Otari never
lets an agent choose the identifiers a call carries: the agent supplies text,
and Otari supplies the `context`.

## Operations

Nine operations. Seven are required of every provider. `ConfirmItem` and
`FlagItem` are optional: a provider that supports them declares the `feedback`
capability, and Otari calls them on no other.

| Operation | Purpose | Request | Response |
|---|---|---|---|
| `GetCapabilities` | Say what the provider supports | Nothing | Protocol version, name, capabilities |
| `Recall` | The items worth handing the model for one turn | A context, the turn, earlier turns, a limit | Items, best first |
| `Search` | The items that best match a query | A context, a query, a limit, optional filters | Items, best first |
| `AddItem` | Offer memory one item | A context and the item | A state and an id where known |
| `GetItem` | One item, with the versions it replaced | A context, an item id | The item and its versions |
| `ForgetItem` | Delete an item and every version it replaced | A context, an item id | How many versions went |
| `ConfirmItem` | Say an item held up in use | A context, an item id | Empty, or where the item now stands |
| `FlagItem` | Say an item is wrong, stale, a duplicate or unsafe | A context, an item id, a reason | Empty, or where the item now stands |
| `EraseWorkspace` | Delete everything kept for a workspace | A workspace id | Empty |

## HTTP/JSON binding

Every path is under the base URL the connection configures, and every body is
JSON. Item operations use `POST` with the item id in the body rather than the
path, so an id of any shape is carried unchanged.

| Operation | Binding |
|---|---|
| `GetCapabilities` | `GET /v1/capabilities` |
| `Recall` | `POST /v1/recall` |
| `Search` | `POST /v1/search` |
| `AddItem` | `POST /v1/items` |
| `GetItem` | `POST /v1/items/get` |
| `ForgetItem` | `POST /v1/items/forget` |
| `ConfirmItem` | `POST /v1/items/confirm` |
| `FlagItem` | `POST /v1/items/flag` |
| `EraseWorkspace` | `POST /v1/erase` |

## Authentication

A provider MAY require a bearer credential. Otari then sends
`Authorization: Bearer <credential>` on every call. The credential belongs to
the connection an administrator configured, not to a member or an agent, and
Otari stores it encrypted. A provider answers a missing or wrong credential with
`401`. Use TLS: the credential and the memory both cross the network.

Every call also carries `Otari-Request-Id`, a fresh UUID for correlating logs.
A provider MAY echo it and MUST NOT depend on it.

## Tenancy

Every call except `GetCapabilities` and `EraseWorkspace` carries a `context`:

| Field | Meaning |
|---|---|
| `workspace_id` | The tenant boundary. Required. |
| `organization_id` | The organization that owns the workspace, where there is one. |
| `member_id` | The member the call runs as. Null for a call about the whole workspace. |
| `manages_workspace` | Whether the member manages the workspace, which lets them forget a workspace item someone else wrote. |
| `manages_workspace` | Whether the member manages the workspace, which lets them forget a workspace item someone else wrote. |
| `session_id` | The trace id of the request's session, where it names one. |
| `model` | The model the request runs on, kept as provenance of a write. |
| `shares` | Whether the workspace scope is on. |
| `settings` | The provider's own settings as the workspace chose them. |

A provider MUST keep workspaces apart: nothing of one workspace is returned to a
call for another, whatever an item id or a query says. It MUST derive its
partitions from `context` alone and never from the text of a query or an item.

Items have a scope. A `workspace` item is shared by the workspace's members. A
`member` item is the member's own and MUST be returned only to calls with that
`member_id`; a provider that cannot keep this apart does not declare
`member_scope`, and Otari then never writes to the member scope. With `shares`
false, a provider serves and keeps the member's own items only.

A provider that records who wrote a workspace item SHOULD let only the writer and
a member with `manages_workspace` forget it, and answer anyone else `404`.

An item id is opaque, any string the provider chose: Otari assumes no shape such as
a UUID, passes it back as it got it, and never builds or parses one. A provider MUST answer `GetItem` and `ForgetItem` with `404` for an
id that does not exist or that the context's member may not see, so an id from
another member or workspace reveals nothing.

## Capabilities

`GetCapabilities` answers `protocol_version`, the provider's `name`, and the
`capabilities` it supports beyond the required operations. A client treats a
capability it does not know as absent. Otari calls this when a connection is set
up or tested; a provider's answer may change only with a deployment.

| Capability | Meaning |
|---|---|
| `member_scope` | Keeps a member's own memory apart from the workspace's, recalled by that member alone. |
| `feedback` | Takes `ConfirmItem` and `FlagItem`, and weighs what it returns by them. It MAY answer `200` with the item's `confidence` and `status` (`active`, or `quarantined` once it was taken out of recall), or `204`. |
| `history` | `GetItem` returns the versions an item replaced. |
| `search_filters` | `Search` narrows by `kinds` and by `since` and `until`, which read an item's `recorded_at`. |
| `review` | Holds a write for an admin itself. Without it, Otari holds the writes a workspace's policy reviews. |
| `tombstones` | Keeps a forgotten fact from coming back when an agent writes it again. |
| `consolidation` | Decides whether a write adds, updates or changes nothing, rather than appending every write. |

Otari never sends `filters` to a provider without `search_filters`, never writes
to the member scope without `member_scope`, and never calls the feedback
operations without `feedback`. A provider that is called anyway answers `501`
with the code `capability_not_supported`.

## Writes and what Otari already did

Otari screens what is written for credentials and personal data, runs the
organization's guardrails, and holds a write for review where the workspace asks
for it and the provider does not declare `review`. What reaches `AddItem` has
passed all of that. `item.external` says the agent marked the text as coming
from an outside source, such as a fetched page, which a provider SHOULD treat as
less trusted.

`AddItem` answers one of three states: `accepted` (kept), `pending` (waiting to
be decided, for a provider that consolidates asynchronously) or `held` (held for
an admin, only for a provider declaring `review`). The `id` is the item's id
where the provider already has one, and may be absent.

## Idempotency

`AddItem`, `ForgetItem` and `EraseWorkspace` carry an `Idempotency-Key` header,
a UUID unique to one logical call. A retry of that call carries the same key. A
provider that sees a key twice MUST do the work once and answer the second call
as it answered the first. A provider SHOULD remember keys for at least 24 hours.
`EraseWorkspace` is also idempotent by nature: erasing what is already gone
succeeds.

The read operations and the feedback operations are safe to repeat.

## Timeouts and failure

Otari bounds how long it waits for every call. Automatic recall, which runs
before a model call, gives up quickly and the request goes on without memory; a
tool call an agent made answers that memory is unavailable. A provider SHOULD
answer `Recall` and `Search` in well under a second and SHOULD NOT hold a
connection open for a slow write: answer `pending` instead.

`EraseWorkspace` is different: Otari keeps asking until it gets `204`. A provider
that cannot finish at once answers `503`, and the call is repeated with the same
`Idempotency-Key`.

## Errors

An error answers a status of 400 or more with a JSON body
`{"error": {"code": "...", "message": "..."}}`. `code` is a short machine code of
letters, digits, `_`, `.` and `-`. `message` is for a person reading a log and
MUST NOT carry the text of an item or a query, because Otari logs it. Otari
never shows a provider's message to an agent.

Status codes:

| Operation outcome | Status | Otari treats it as |
|---|---|---|
| Success with a body | `200` | The answer |
| Success without a body | `204` | The answer |
| The request is malformed or unservable | `400` | A provider failure |
| The credential is missing or wrong | `401` | A provider failure, which an administrator must fix |
| No such item the member may see | `404` | The item does not exist |
| Too many calls | `429` | A provider failure, to retry later |
| The capability was not declared | `501` | A capability error |
| The provider cannot answer now | `503` | A provider failure, safe to repeat |

A provider failure is never fatal to the request: recall proceeds without
memory, and a tool call answers that memory is unavailable. A `404` is returned
only by the item operations.

## Privacy

A provider stores what it is sent as plaintext. Otari seals the memory it keeps
itself under a data key of the workspace, so nothing an agent wrote is readable
at rest; it cannot do that for a service it only calls, because the provider has
to read the text to search it. Connecting a provider therefore moves the text of
every memory write, every recall query and the turn that triggered it to that
company, under that company's retention, residency and security terms. An
administrator who connects one is deciding that, and the organization's policy
(for example the provider country gate and the guardrails that screen what is
written) applies before the text leaves. Credentials and personal data Otari
screens out of a write are not sent. A provider MUST NOT use the memory of one
tenant to serve another, and SHOULD document its retention and how it honors
`EraseWorkspace`.

## Versioning and extension

`protocol_version` is a major version, `1` here. A change a provider or a client
on the older version could not tolerate is a new major version and a new path
prefix (`/v2`), served beside `/v1` while both are supported. Everything else is
additive: a new optional field, a new capability name, a new error code. So a
reader MUST ignore a field it does not know, and a provider MUST ignore a
request field it does not know. Every object schema in the OpenAPI document
accepts additional properties for this reason.

A worked `AddItem` request body:

```json
{
  "context": {
    "workspace_id": "5b6c1c36-7d3e-4c52-9f0b-0c3f1f6a9d11",
    "member_id": "0f7a8f0e-2a53-47a7-8a43-2f3a8e2f8d90",
    "shares": true
  },
  "item": {
    "text": "The release branch is cut on Thursdays.",
    "kind": "fact",
    "scope": "workspace",
    "external": false,
    "observed_at": "2026-11-27T09:30:00Z"
  }
}
```

## MCP binding

A provider that is an MCP server implements the operations as tools: the tools
Otari's own memory offers agents over MCP ([The tools](memory.md#the-tools)), under
the same names, taking the same arguments and answering the same results, plus
three of its own. A server that offers Otari's six tools and `memory_erase`
connects with nothing configured. The semantics are this document's: tenancy, capabilities, the write
states, idempotency, timeouts, errors and privacy hold as written above, and only
how each travels changes.

| Operation | Tool | Required |
|---|---|---|
| `GetCapabilities` | `memory_capabilities` | No: without it, capabilities are read from the tools (below) |
| `Recall` | `memory_recall` | No: without it, `Recall` is `memory_search` with the turn as its query |
| `Search` | `memory_search` | Yes |
| `AddItem` | `memory_propose` | Yes |
| `GetItem` | `memory_get` | Yes |
| `ForgetItem` | `memory_forget` | Yes |
| `ConfirmItem` | `memory_confirm` | With `feedback` |
| `FlagItem` | `memory_flag` | With `feedback` |
| `EraseWorkspace` | `memory_erase` | Yes |

**Transport.** MCP's Streamable HTTP transport, protocol version `2025-03-26`,
`2025-06-18` or `2025-11-25`. The connection's address is the server's MCP
endpoint, used as given. Otari sends `initialize`, the
`notifications/initialized` notification, `tools/list` and `tools/call`, accepts
an answer as one JSON message or as an SSE stream, and sends the `Mcp-Session-Id`
a server gives at `initialize` with every later message. A server that forgets a
session answers `404`, and Otari opens a new one. Otari keeps one session per
connection across requests, opened with the connection's credential. stdio is
not a binding: Otari launches no processes.

**Authentication.** As the HTTP binding: `Authorization: Bearer <credential>`, or
the whole credential under another header where the connection names one
(`auth_header`), for a server that wants, for example, `X-Api-Key`.

**Arguments and results.** Those of Otari's own tools, so an agent's call and
Otari's are the same call. `memory_search` takes `query` (at most 2,000
characters), `limit` (1 to 10) and, with `search_filters`, `kind` (a list of
kinds), `since` and `until`, and answers `{"results": [entry, ...]}`. An entry
carries `id`, `text`, `kind`, `scope`, `trust`, `confidence`, `version`,
`created_at` (the item's `recorded_at`), `observed_on` and `relevance`.
`memory_get` takes `id` and answers `{"entry": entry, "versions": [entry, ...]}`.
`memory_propose` takes `text`, `kind`, `scope` and `from_external_source` (the
item's `external`) and answers `proposal_id` (the item's id, or null) and
`state`. `memory_forget` takes `id` and answers `versions_deleted`.
`memory_confirm` takes `id`, `memory_flag` takes `id` and `reason`, and both
answer `confidence` and `status`. The three tools of the binding's own:
`memory_recall` takes `turn`, `previous_turns` and `limit` and answers as
`memory_search` does; `memory_erase` takes nothing, deletes everything kept for
the workspace its `_meta` names and answers `{}`;
`memory_capabilities` takes nothing and answers the body of `GetCapabilities`.
A server answers in `structuredContent`, or in one text block holding the JSON.

**Tenancy travels in `_meta`, never in the arguments.** Every `tools/call` but
`memory_capabilities` carries the `context` object of [Tenancy](#tenancy) in its
`_meta`, under the key `ai.otari/context`; `memory_erase`'s holds `workspace_id`
alone. The arguments stay what an agent sends, which names no tenant. A server
MUST derive its partitions from `ai.otari/context` as the HTTP binding's provider
derives them from `context`, and MUST trust it only on a call made with the
credential it gave Otari: an agent that reaches the same server directly is a
tenant its own credential names, not one its `_meta` claims.

The other `_meta` keys: `ai.otari/request_id` on every call, as
`Otari-Request-Id`; `ai.otari/idempotency_key` on `memory_propose`,
`memory_forget` and `memory_erase`, as `Idempotency-Key`, with the same
obligations; and `ai.otari/observed_at` on `memory_propose`, the item's
`observed_at`.

**Capabilities.** Where the server lists `memory_capabilities`, Otari asks it,
and drops a capability the tools cannot serve: `feedback` without
`memory_confirm` and `memory_flag`, `search_filters` without `kind`, `since`
and `until` in `memory_search`'s input schema, and `member_scope` without
`member` among `memory_propose`'s `scope` values. Without it, those three are
read from the tools that way, and no other is declared. A connection test fails
when a required tool is missing, and says which. `memory_erase` is required
because deleting a workspace's data cannot depend on what a server chose to
offer: a server that cannot erase one workspace's memory does not connect.

**Slow writes.** A server SHOULD NOT hold `memory_propose` open while it
extracts or consolidates. It answers `pending` at once, or it takes the tool as an
MCP task: it declares `tasks.requests.tools.call` and lists `memory_propose` with
`execution.taskSupport` `optional` or `required`. Otari then calls it as a task,
takes the `CreateTaskResult` as `pending`, and does not poll for its result.

**Errors.** A tool's refusal is a result with `isError: true`. Its
`structuredContent` carries `{"error": {"code": "..."}}` with the HTTP binding's
codes: `not_found` from an item tool is the item not existing, and
`capability_not_supported` a capability error. Any other error result, a
JSON-RPC error and an HTTP status of 400 or more are a provider failure. Otari
never shows an error's text to an agent, and its text MUST NOT carry an item or a
query.

A server whose tools have other names and shapes, such as the reference
`server-memory` or OpenMemory, does not implement this binding. Otari can still
connect one through a mapping the operator writes, which the
[any-memory README](../any-memory/README.md#mcp) describes; what it can and cannot
do then is the mapping's, not this contract's. A mapping must name a tool that
erases one workspace, and may not carry a credential: the credential is the
connection's, stored encrypted.

## Checking an implementation

`scripts/check_memory_provider_conformance.py --base-url <url>` drives a running
provider through the required operations, and through the optional ones it
declares, validating every request and response against the OpenAPI document. It
writes into a workspace of its own with a fresh id and erases it at the end.
