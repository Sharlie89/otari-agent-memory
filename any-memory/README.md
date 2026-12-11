# any-memory

One interface to agent memory providers, built the way
[any-llm](https://github.com/mozilla-ai/any-llm) is: import it, point it at a
service, call it. otari is its first consumer, not its owner, so it runs without
otari.

It depends on `httpx` and `pydantic` and nothing else. Providers are called over
HTTP directly, with no vendor SDKs.

## Calling a provider

```python
from datetime import UTC, datetime

from any_memory import AnyMemory, Context, Write

ctx = Context(workspace_id="w1", member_id="m1")

async with AnyMemory.create("otari-protocol", api_base="https://memory.example.com", api_key="...") as memory:
    await memory.add(
        ctx,
        Write(
            text="We deploy on Thursdays.",
            kind="fact",
            scope="workspace",
            external=False,
            observed_at=datetime.now(UTC),
        ),
    )
    items = await memory.search(ctx, "when do we deploy", limit=5)
    await memory.forget(ctx, items[0].id)

AnyMemory.get_supported_providers()
AnyMemory.get_provider_metadata("everos")
```

`create` takes:

- `api_base`: the service's URL. Required: a memory provider is a service you run or rent.
- `api_key`: sent as `Authorization: Bearer <key>` when set, unless the provider's own scheme differs
  (`mem0` sends `Token <key>`, `zep` sends `Api-Key <key>`, `cognee` sends `X-Api-Key: <key>`).
- `timeout`: seconds per request, 10 by default.
- `client`: an `httpx.AsyncClient` you own. The provider sends every request through it, with its own
  timeout and without following a redirect, and never closes it or changes its settings.
- `capabilities`: what you take the provider to declare (for example what a connection test found),
  instead of asking it.
- The provider's own settings, by name. A name the provider does not list raises `UnsupportedSettingError`.

Every request carries `User-Agent: any-memory/<version>`.

The operations are `recall`, `search`, `get`, `add`, `forget`, `confirm`, `flag` and `erase`,
mirroring Otari's memory port. The `Context` is the only source of tenancy: a provider derives every
partition from its `workspace_id`, `member_id` and `organization_id`, and never from the text of a
query or a write, so a host that fills it from what it authorized keeps agents from naming a tenant.

## Capabilities

Beyond the required calls a provider declares what it can do: `member_scope`, `feedback`, `history`,
`search_filters`, `review`, `tombstones`, `consolidation`. `capabilities()` returns them. Calling
what a provider does not declare (a member-scope write, `confirm` or `flag`, search `filters`) raises
`CapabilityNotSupportedError` without a request.

## Errors

A failed call raises `ProviderError` with the provider's name, a `tag` and the HTTP `status` when there
is one; `ItemNotFoundError` is the subclass for an item the member may not see.
`CapabilityNotSupportedError`, `MissingSettingError`, `UnsupportedSettingError`,
`InvalidSettingError` (a setting the provider takes, with a value it refuses; its `reason` names what is
wrong, never the value) and `UnsupportedProviderError` are the others, all deriving from `AnyMemoryError`. None carries a response
body, a URL or a credential. A transport failure is tagged `timeout` or `network`, a redirect
`http_error`, and an answer of the wrong shape `unexpected_response`.

## Providers

### `otari-protocol`

Any service that implements the [memory provider protocol](../docs/memory-provider-protocol.md), whose
shapes are in [`docs/public/memory-provider-openapi.yaml`](../docs/public/memory-provider-openapi.yaml).
A company implements it and connects with no Otari code.
`scripts/check_memory_provider_conformance.py --base-url <url>` checks a running service against it.
Capabilities are asked of the service once (`GET /v1/capabilities`).

### `everos`

[EverOS](https://github.com/EverMind-AI/EverOS) over its `/api/v2` REST API. It does not implement the
protocol above, so this adapter maps Otari's model onto its own:

| Otari | EverOS |
|---|---|
| workspace | `project_id` (inside one `app_id`, the `app_id` setting, `otari` by default) |
| member | a user owner: `user_id` is the member id |
| workspace scope | a second user owner named by the `workspace_owner` setting (`workspace` by default) |
| `add` | `POST /memory/add` of one message from the owner with `async_mode`, then `POST /memory/flush` |
| `recall`, `search` | `POST /memory/search` once per owner the member may see (EverOS takes exactly one), merged by score; method from the `search_method` setting (`hybrid` by default) |
| `get`, `forget` | the episode id names its owner; `get` pages `POST /memory/get`, `forget` is `POST /memory/delete_by_ids` |
| `erase` | `POST /memory/purge` and `/purge/confirm` for the workspace's project, then the job is polled |

The limits, which `capabilities()` states by declaring `member_scope` and nothing else:

- No `feedback`, `review`, `tombstones`, `history` or `search_filters`, and no `consolidation` as Otari
  means it: EverOS extracts from messages with its own model.
- EverOS keeps no item kind, so every item comes back as `fact`, and `recall` ignores earlier turns.
- A write is a message that EverOS extracts memory from, so it may keep nothing, and it answers no item
  id: the receipt's `id` is `None`, and its state is `pending` when EverOS queued the work.
- A write is sent with `async_mode`. Without it EverOS runs the extraction model inside the request,
  which outlasts the default timeout: the write would fail although EverOS keeps what it extracts.
- It has no read by id: `get` pages the owner's episodes (up to 500).
- An agent owner would hold the cases and skills EverOS learns from agent runs, not the facts Otari's
  workspace scope holds, so the workspace scope is a user owner instead.
- It has no authentication of its own and expects a gateway in front; `api_key` is sent as a bearer
  credential for that gateway.

### `mem0`

The [Mem0 Platform](https://mem0.ai) over its REST API, at `https://api.mem0.ai`. It needs an API key,
sent as `Authorization: Token <key>`; the key names the Mem0 project.

| Otari | Mem0 |
|---|---|
| workspace | `app_id`: every memory written carries it, and every search filters on it |
| member | `user_id` `<workspace>:<member>` |
| workspace scope | `user_id` `<workspace>:workspace` |
| `add` | `POST /v3/memories/add/` of one user message, with `timestamp` set to when it was observed and the Otari kind in `metadata` |
| `recall`, `search` | `POST /v3/memories/search/` once per owner the member may see, filtered on the `app_id` and the `user_id`, merged by score |
| `get` | `GET /v1/memories/{id}/`; a memory outside the workspace or of an owner the member may not see is not found |
| `forget` | `GET` then `DELETE /v1/memories/{id}/` |
| `confirm`, `flag` | `GET` then `POST /v1/feedback/`: `POSITIVE`, `NEGATIVE`, or `VERY_NEGATIVE` for `unsafe`, with the reason |
| `erase` | `DELETE /v1/memories/?app_id=<workspace>`, which Mem0 queues |

It declares `member_scope` and `feedback`. The limits:

- A write always extracts asynchronously: Mem0 answers an event at once, so the receipt is `pending` with
  no item id, and extraction may keep nothing or several memories.
- No `review`, `tombstones` or `history`: v3 extraction only adds. No `search_filters` either: Mem0
  narrows by date, but not by the kind kept in `metadata`.
- Mem0 keeps no author, so only a member who manages the workspace forgets a workspace memory.
- Feedback tells Mem0 what to learn from; it says nothing of where the item stands, so `confirm` and
  `flag` return `None`.
- Mem0 takes no idempotency key, so a write repeated after a lost answer may be extracted twice.

### `zep`

[Zep Cloud](https://www.getzep.com) over its v4 REST API, at `https://api.getzep.com`. It needs a project
API key, sent as `Authorization: Api-Key <key>`.

| Otari | Zep |
|---|---|
| member | a Zep user with `user_id` `otari:<workspace>:<member>`, and its graph |
| workspace scope | a Zep user with `user_id` `otari:<workspace>:workspace`, and its graph |
| an item | a fact: an edge of the owner's graph |
| `add` | `POST /graphs/{graph}/episodes` with `reference_time` set to when it was observed; the owner's user is created on its first write |
| `recall`, `search` | `POST /graphs/{graph}/search/edges` on each graph the member may see, merged by score |
| `get`, `forget` | `GET` or `DELETE /graphs/{graph}/edges/{id}`, on each graph the member may see |
| `erase` | `POST /users/list` for the workspace's users, then `DELETE /users/{uuid}` for each, which deletes their graphs |

It declares `member_scope`. The limits:

- A write is an episode Zep extracts facts from in the background, so the receipt is `pending` with no
  item id, and it may yield no fact or several.
- A fact Zep marked as superseded (`expired_at`) or no longer true (`invalid_at` in the past) is left out
  of `recall` and `search`. Zep keeps such facts for history, but this adapter does not declare `history`.
- Zep keeps no Otari kind on a fact, so every item comes back as `fact`. No `feedback`, `review`,
  `tombstones` or `search_filters`.
- Forgetting deletes the fact's edge, not the episode it came from or the nodes it joins. Zep keeps no
  author, so only a member who manages the workspace forgets a workspace fact.
- Each call looks the owner's graph up first (`POST /graphs/lookup`), so a recall is up to four requests,
  two of them in parallel per owner.

### `cognee`

[Cognee](https://www.cognee.ai) over its HTTP API, under `/api/v1`. A Cognee Cloud tenant serves the same API
as a self-hosted server at its own host, `https://tenant-<id>.aws.cognee.ai` (or `.gcp.cognee.ai`), which is
the `api_base`. It needs an API key, sent as `X-Api-Key: <key>`; the base URL names the tenant, so no
`X-Tenant-Id` is sent.

| Otari | Cognee |
|---|---|
| workspace scope | the dataset `otari__<workspace>` |
| member | the dataset `otari__<workspace>__<member>` |
| an item | a data item: one write is one text document, and its id is the data item's |
| `add` | `POST /remember` of the text as a file upload, with `datasetName`, `run_in_background` and `self_improvement` off; the dataset is created by its first write |
| `recall`, `search` | `POST /search` with `search_type` `CHUNKS` on each dataset the member may see, merged by score, one item per document |
| `get` | `GET /datasets/{dataset}/data/{id}/raw` on each dataset the member may see |
| `forget` | that read, then `DELETE /datasets/{dataset}/data/{id}` |
| `erase` | `GET /datasets`, then `DELETE /datasets/{id}` for the workspace's dataset and each member's |

In a dataset name, a character other than a letter, a digit or `-` is written as `_` and its UTF-8 bytes in
hex, so no two owners share a name and `erase` matches a workspace's datasets by exact name or exact prefix
(`otari__ws-1__` never matches `otari__ws-10`). A call lists the datasets when it meets an owner whose
dataset it has not found yet, and the object keeps the ids it found.

An item is the data item rather than a passage or a graph node because that is what Cognee reads, deletes
and lists by id inside a dataset, so `get` and `forget` can check the dataset first. It declares
`member_scope`. The limits:

- A write is stored, then chunked, embedded and extracted into a graph in the background, so the receipt is
  `pending` with no item id, and the item is found only once Cognee has indexed it. Without
  `run_in_background`, `/remember` runs that work inside the request.
- The text is uploaded as a file, not sent as `raw_data`, which Cognee reads as a URL, a path or a
  connection string when it looks like one. Each upload has a file name of its own (the write's idempotency
  key where it has one), since Cognee refuses a file whose name it holds with other content.
- A search hit is a passage. Each document counts once, with its best passage as its text and the
  passage's cosine distance turned into a relevance (`1 - distance`). Otari writes are short, so a passage
  is usually the whole write; `get` returns the whole write.
- The Otari kind, whether the text came from outside and when it was observed go in the document's
  `external_metadata`, which nothing reads back: every item comes back as `fact`. No `feedback`, `review`,
  `tombstones`, `history` or `search_filters`.
- Forgetting deletes the data item with its passages and the graph only it produced. Cognee keeps no author,
  so only a member who manages the workspace forgets a workspace item.
- It needs Cognee's backend access control, which keeps one store per dataset and which Cognee Cloud runs.
  Without it Cognee searches a store every dataset shares, and a search is refused with
  `access_control_required`. Two datasets the key may read under one name (one shared by another user)
  are refused with `ambiguous_dataset`.
- An error is tagged with Cognee's `code` where it sends one, else the error class its `detail` ends with
  (`PermissionDeniedError`), else `http_<status>`.

### `mcp`

A memory server reached over MCP's Streamable HTTP transport, with no MCP SDK: the library speaks the
few JSON-RPC messages it needs itself (`initialize`, `notifications/initialized`, `tools/list`,
`tools/call`), reads an answer sent as JSON or as an SSE stream, and keeps the server's
`Mcp-Session-Id` for the provider object's life, opening a new session once when the server forgets
one. `api_base` is the server's MCP endpoint, used as given. No stdio. MCP is a transport, not a
memory standard, so the provider has two modes.

**Otari's tool convention**, with no `mapping`: the server offers the tools Otari's own memory offers
agents, under the same names, arguments and results. That is the protocol's
[MCP binding](../docs/memory-provider-protocol.md#mcp-binding), which says what each tool takes and
answers. `memory_search`, `memory_get`, `memory_propose`, `memory_forget` and `memory_erase` are required
(deleting a workspace's data cannot depend on what a server chose to offer); `memory_confirm` and
`memory_flag` carry `feedback`; `memory_recall` and `memory_capabilities` are optional. The `Context` travels in each call's `_meta` under
`ai.otari/context`, never in the arguments. Capabilities are asked of `memory_capabilities` where it
is listed, and otherwise read from the tools: `feedback` from the feedback tools, `search_filters`
from `kind`, `since` and `until` in `memory_search`'s schema, `member_scope` from `member` among
`memory_propose`'s scopes.

**A mapping**, the `mapping` setting, for a server with tools of its own. It is data, checked when the
provider is built (`InvalidSettingError` says what is wrong), never a template that runs:

```python
mapping = {
    # Required: the tools that search, write and erase a workspace (erase below).
    "search": {
        "tool": "search_nodes",
        # Argument path -> a source, or {"value": <constant>}.
        "arguments": {"query": "query", "workspace": "workspace_id"},
        # Where the result keeps its items, and where each item keeps what memory reads.
        "results": {"items": "entities", "id": "name", "text": "observations"},
    },
    "add": {
        "tool": "create_entities",
        "arguments": {
            "entities.0.name": "write_id",
            "entities.0.entityType": "workspace_id",
            "entities.0.observations.0": "text",
        },
        "id": "0.name",  # where the result holds the new item's id; optional
        "state": "accepted",  # or "pending" for a server that decides later
    },
    # Optional: recall (else search with the turn), get, forget, confirm, flag.
    "get": {
        "tool": "open_nodes",
        "arguments": {"names.0": "item_id", "workspace": "workspace_id"},
        "results": {"items": "entities", "id": "name", "text": "observations"},
    },
    "forget": {"tool": "delete_entities", "arguments": {"entityNames.0": "item_id", "workspace": "workspace_id"}},
    "erase": {"tool": "delete_workspace", "arguments": {"workspace": "workspace_id"}},
    "capabilities": ["tombstones"],  # declared by hand
    "shared_by_all_workspaces": False,
}
```

- A path is dot-separated names and list indexes (below 16), at most five deep: `entities.0.name`
  builds, or reads, `{"entities": [{"name": ...}]}`.
- The sources are `workspace_id`, `organization_id`, `member_id`, `session_id` and `model` for every
  call, and per operation: `query`, `limit`, `kinds`, `since`, `until` (search); `turn`, `limit`
  (recall); `text`, `kind`, `scope`, `external`, `observed_at` and `write_id`, the write's
  idempotency key or a fresh UUID (add); `item_id` (get, forget, confirm, flag); `reason` (flag);
  erase has `workspace_id` alone. A source a call has no value for is left out.
- Every tool must send `workspace_id`, which the server must keep workspaces apart by, unless
  `shared_by_all_workspaces` says the server keeps one memory everyone who chooses it shares.
  `erase` is required and always sends `workspace_id`: it deletes one workspace's memory, never
  everyone's. A server with no tool for that cannot be mapped.
- A mapping is not secret. A constant under an argument named like a credential (`authorization`,
  `api_key`, `token`, `secret`, `password` and the like, compared without case, `-` or `_`) is
  refused: the key is `api_key`, sent as the credential.
- A capability needs what it stands for: `feedback` needs `confirm` and `flag`; `search_filters`
  needs search to send `kinds`, `since` and `until`; `member_scope` needs add to send `scope` and
  `member_id`, and search and recall `member_id`. `history` and `review` cannot be declared:
  versions and held writes are not read from a mapped tool.
- An item's `text` is a string, or a list of strings joined by new lines; `relevance` is clamped to
  0 to 1; `recorded_at` is an ISO time, read as UTC without a zone. A mapped get may answer one
  object where `results.items` points (or as the whole result, without it), read as the one item;
  search and recall must answer a list. Items come back as `fact`, and in
  the workspace scope unless `results.scope` names where the scope is. A mapped forget counts one
  version, and a mapped confirm or flag says nothing about the item. An operation the mapping leaves
  out raises `ProviderError` tagged `operation_not_mapped`.

The connection test (`probe`) opens a session and lists the tools. It raises `MissingToolError`
(a `ProviderError` tagged `missing_tool`, whose `tools` name what is missing) when a required tool
is missing in the convention, or a tool the mapping names is.

Either way, a write runs as an MCP task where the server takes the write tool as one (it declares
`tasks.requests.tools.call` and lists the tool with `execution.taskSupport` `optional` or
`required`): the server answers at once while it works, the receipt is `pending` with no id, and the
task is not polled. `api_key` is sent as `Authorization: Bearer <key>`, or as the whole value of the
header the `auth_header` setting names (`X-Api-Key`, say), which may not be one the transport sets.
A tool's error result is tagged with its `structuredContent.error.code` where it has one
(`not_found` from an item call is `ItemNotFoundError`), else `tool_error`; a JSON-RPC error is tagged
`rpc_<code>`.

## Adding a provider

A provider is one module under `src/any_memory/providers/`, listed in `_registry.py`, with its own
`tests/test_<name>.py`. The checklist it follows is the memory section of the
[any-provider skill](../.github/skills/any-provider/SKILL.md#memory-checklist-any-memory).

## Tests

From the repository root, `make test-libs` runs this package's tests apart from the gateway's.
`tests/test_conformance.py` holds the checks every provider must pass. A provider joins them by adding
a fake of its service to `SCENARIOS`, which behaves as the real service does on a write, slow paths
included; the suite fails until it has one.

## Privacy

A provider stores what it is sent as plaintext. Otari seals the memory it keeps itself, but it cannot
for a service it only calls, because the service has to read the text to search it. Connecting a
provider sends it the text of every write, every recall query and the turn that triggered it, under that
provider's own retention, residency and security terms. Check them before connecting one.
