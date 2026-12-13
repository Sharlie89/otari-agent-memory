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
AnyMemory.get_provider_metadata("otari-protocol")
```

`create` takes:

- `api_base`: the service's URL. Required: a memory provider is a service you run or rent.
- `api_key`: sent as `Authorization: Bearer <key>` when set.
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
`CapabilityNotSupportedError`, `MissingSettingError`, `UnsupportedSettingError` and
`UnsupportedProviderError` are the others, all deriving from `AnyMemoryError`. None carries a response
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
