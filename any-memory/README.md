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
- `api_key`: sent as `Authorization: Bearer <key>` when set, unless the provider's own scheme differs
  (`zep` sends `Api-Key <key>`).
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
