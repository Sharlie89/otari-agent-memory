"""The cognee provider: owners as datasets, items as data items, and what it declares."""

import email
import email.message
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from _any_memory_recorder import Recorder

from any_memory import (
    AnyMemory,
    Capability,
    CapabilityNotSupportedError,
    Context,
    ItemNotFoundError,
    MissingSettingError,
    ProviderError,
    SearchFilters,
    UnsupportedSettingError,
    Write,
)

CTX = Context(workspace_id="ws-1", organization_id="org-1", member_id="mem-1", session_id="s1")
MEMBER = "otari__ws-1__mem-1"
WORKSPACE = "otari__ws-1"
DATASETS = {MEMBER: "d0000000-0000-4000-8000-000000000001", WORKSPACE: "d0000000-0000-4000-8000-000000000002"}
DOC_M = "a0000000-0000-4000-8000-00000000000a"
DOC_W = "b0000000-0000-4000-8000-00000000000b"
DOC_X = "c0000000-0000-4000-8000-00000000000c"
Make = Callable[..., tuple[AnyMemory, Recorder]]
Route = Callable[[httpx.Request], httpx.Response]


def _hit(document: str, distance: float | None = 0.5, **extra: Any) -> dict[str, Any]:
    return {
        "id": "f0000000-0000-4000-8000-00000000000f",
        "text": f"passage of {document[:1]}",
        "document_id": document,
        "document_name": f"otari-{document}.txt",
        "chunk_index": 0,
        "created_at": 1795771800000,
        "type": "IndexSchema",
        **({} if distance is None else {"score": distance}),
        **extra,
    }


def _listing(datasets: dict[str, str]) -> list[dict[str, Any]]:
    created = "2026-12-01T10:00:00Z"
    return [{"id": i, "name": n, "createdAt": created, "ownerId": "u-1"} for n, i in datasets.items()]


def _cognee(datasets: dict[str, str] | None = None, **routes: Route) -> Route:
    """A Cognee tenant holding ``datasets``; a route not given answers 500."""
    known = DATASETS if datasets is None else datasets

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if path == "/datasets" and request.method == "GET":
            return httpx.Response(200, json=_listing(known))
        for name, route in routes.items():
            if name in path:
                return route(request)
        return httpx.Response(500)

    return answer


def _make(make_provider: Make, answer: Route) -> tuple[AnyMemory, Recorder]:
    return make_provider("cognee", answer, api_key="c-key", api_base="https://tenant-1.aws.cognee.ai/")


def _searched(request: httpx.Request) -> str:
    dataset_id: str = json.loads(request.content)["dataset_ids"][0]
    return dataset_id


def _per_dataset(hits: dict[str, list[dict[str, Any]]]) -> Route:
    """Cognee's search with access control: one entry per dataset searched."""

    def search(request: httpx.Request) -> httpx.Response:
        dataset_id = _searched(request)
        entry = {"dataset_id": dataset_id, "dataset_name": "n", "dataset_tenant_id": "t"}
        return httpx.Response(200, json=[{**entry, "search_result": hits.get(dataset_id, [])}])

    return search


def _form(request: httpx.Request) -> dict[str, tuple[str | None, bytes]]:
    """A multipart request's fields, by name, as (file name, content)."""
    head = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
    message = email.message_from_bytes(head + request.read())
    fields: dict[str, tuple[str | None, bytes]] = {}
    for part in message.get_payload():
        assert isinstance(part, email.message.Message)
        content = part.get_payload(decode=True)
        assert isinstance(content, bytes)
        fields[str(part.get_param("name", header="content-disposition"))] = (part.get_filename(), content)
    return fields


def test_it_declares_member_scope_and_needs_a_key() -> None:
    metadata = AnyMemory.get_provider_metadata("cognee")
    assert metadata.capabilities == frozenset({Capability.MEMBER_SCOPE})
    assert metadata.requires_api_key and metadata.settings == ()
    with pytest.raises(MissingSettingError):
        AnyMemory.create("cognee", api_base="https://tenant-1.aws.cognee.ai")
    with pytest.raises(UnsupportedSettingError):
        AnyMemory.create("cognee", api_base="https://tenant-1.aws.cognee.ai", api_key="k", tenant_id="t")


@pytest.mark.asyncio
async def test_search_runs_chunks_on_each_owners_dataset_and_merges_by_score(make_provider: Make) -> None:
    hits = {
        DATASETS[MEMBER]: [_hit(DOC_M, 0.6)],
        DATASETS[WORKSPACE]: [_hit(DOC_W, 0.3), _hit(DOC_W, 0.5, text="a worse passage"), _hit(DOC_X, 1.4)],
    }
    memory, sent = _make(make_provider, _cognee(search=_per_dataset(hits)))
    items = await memory.search(CTX, "deploys", limit=5)
    assert [(item.id, item.scope) for item in items] == [(DOC_W, "workspace"), (DOC_M, "member"), (DOC_X, "workspace")]
    assert [item.relevance for item in items] == pytest.approx([0.7, 0.4, 0.0])
    assert items[0].text == "passage of b" and items[0].kind == "fact" and items[0].observed_on is None
    assert items[0].recorded_at == datetime(2026, 11, 27, 9, 30, tzinfo=UTC)
    assert sent.requests[0].url.path == "/api/v1/datasets"
    assert sent.requests[0].headers["X-Api-Key"] == "c-key"
    searches = [r for r in sent.requests if r.url.path == "/api/v1/search"]
    assert sorted(json.loads(r.content)["dataset_ids"][0] for r in searches) == sorted(DATASETS.values())
    assert json.loads(searches[0].content) == {
        "search_type": "CHUNKS",
        "query": "deploys",
        "dataset_ids": [json.loads(searches[0].content)["dataset_ids"][0]],
        "top_k": 5,
    }


@pytest.mark.asyncio
async def test_a_found_dataset_is_not_listed_again(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _cognee(search=_per_dataset({})))
    await memory.search(CTX, "q", limit=1)
    await memory.recall(CTX, "turn", ["earlier"], limit=1)
    assert sent.paths().count("/api/v1/datasets") == 1


@pytest.mark.asyncio
async def test_an_owner_with_no_dataset_yet_has_no_memory(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _cognee(datasets={WORKSPACE: DATASETS[WORKSPACE]}, search=_per_dataset({})))
    assert await memory.recall(CTX, "turn", [], limit=3) == []
    assert [_searched(r) for r in sent.requests if r.url.path.endswith("/search")] == [DATASETS[WORKSPACE]]
    memory, sent = _make(make_provider, _cognee(datasets={}))
    assert await memory.search(CTX, "q", limit=3) == []
    assert sent.paths() == ["/api/v1/datasets"]


@pytest.mark.asyncio
async def test_without_sharing_only_the_members_dataset_is_searched(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _cognee(search=_per_dataset({})))
    await memory.search(CTX.model_copy(update={"shares": False}), "q", limit=1)
    assert [_searched(r) for r in sent.requests if r.url.path.endswith("/search")] == [DATASETS[MEMBER]]


@pytest.mark.asyncio
async def test_a_dataset_not_indexed_yet_answers_no_items(make_provider: Make) -> None:
    no_data = httpx.Response(404, json={"detail": "No searchable memory in dataset 'x' [NoDataError]"})
    memory, _ = _make(make_provider, _cognee(search=lambda r: no_data))
    assert await memory.search(CTX, "q", limit=3) == []


@pytest.mark.asyncio
async def test_an_entry_for_another_dataset_is_left_out(make_provider: Make) -> None:
    def search(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"dataset_id": "elsewhere", "search_result": [_hit(DOC_X)]}])

    memory, _ = _make(make_provider, _cognee(search=search))
    assert await memory.search(Context(workspace_id="ws-1"), "q", limit=3) == []


@pytest.mark.asyncio
async def test_a_search_without_access_control_is_refused(make_provider: Make) -> None:
    memory, _ = _make(make_provider, _cognee(search=lambda r: httpx.Response(200, json=[_hit(DOC_X)])))
    with pytest.raises(ProviderError) as raised:
        await memory.search(Context(workspace_id="ws-1"), "q", limit=3)
    assert raised.value.tag == "access_control_required"


@pytest.mark.asyncio
async def test_two_datasets_under_one_name_are_refused(make_provider: Make) -> None:
    listing = _listing({WORKSPACE: DATASETS[WORKSPACE]}) + _listing({WORKSPACE: DATASETS[MEMBER]})
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json=listing))
    with pytest.raises(ProviderError) as raised:
        await memory.search(Context(workspace_id="ws-1"), "q", limit=3)
    assert raised.value.tag == "ambiguous_dataset"


@pytest.mark.asyncio
async def test_ids_outside_letters_digits_and_dashes_are_escaped(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _cognee(remember=lambda r: httpx.Response(200, json={"status": "running"})))
    write = Write(text="x", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    await memory.add(Context(workspace_id="w_1.é", member_id="m 1"), write)
    assert _form(sent.requests[-1])["datasetName"][1] == b"otari__w_5f1_2e_c3_a9__m_201"


@pytest.mark.asyncio
async def test_add_uploads_the_text_to_remember_in_the_background(make_provider: Make) -> None:
    running = {"status": "running", "dataset_name": WORKSPACE, "dataset_id": None, "pipeline_run_id": None}
    memory, sent = _make(make_provider, _cognee(remember=lambda r: httpx.Response(200, json=running)))
    write = Write(
        text="We deploy on Thursdays.",
        kind="decision",
        scope="workspace",
        external=True,
        observed_at=datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
        idempotency_key="5b0c7c1e-4d0c-4d57-9d8e-0c0d3b4f6a11",
    )
    receipt = await memory.add(CTX, write)
    assert (receipt.state, receipt.id) == ("pending", None)
    assert sent.paths() == ["/api/v1/remember"]
    form = _form(sent.requests[0])
    assert form["data"] == ("otari-5b0c7c1e-4d0c-4d57-9d8e-0c0d3b4f6a11.txt", b"We deploy on Thursdays.")
    assert form["datasetName"][1] == WORKSPACE.encode()
    assert form["run_in_background"][1] == b"true" and form["self_improvement"][1] == b"false"
    assert json.loads(form["external_metadata"][1]) == [
        {"otari_kind": "decision", "otari_external": True, "otari_observed_at": "2026-11-27T09:30:00+00:00"}
    ]
    assert "raw_data" not in form


@pytest.mark.asyncio
async def test_a_member_write_is_the_members_and_needs_one(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _cognee(remember=lambda r: httpx.Response(200, json={"status": "running"})))
    write = Write(text="Prefers dark mode", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    await memory.add(CTX, write)
    assert _form(sent.requests[0])["datasetName"][1] == MEMBER.encode()
    file_name = _form(sent.requests[0])["data"][0] or ""
    assert file_name.startswith("otari-") and file_name.endswith(".txt")
    with pytest.raises(ProviderError) as raised:
        await memory.add(Context(workspace_id="ws-1"), write)
    assert raised.value.tag == "member_required" and len(sent.requests) == 1


def _items(held: dict[str, tuple[str, str]]) -> Route:
    """Data items by id, as (dataset id, text); a delete answers Cognee's receipt."""

    def answer(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        dataset_id, data_id = parts[4], parts[6]
        found = held.get(data_id)
        if request.method == "DELETE":
            status = "success" if found and found[0] == dataset_id else "not_found"
            return httpx.Response(200, json={"status": status, "datasetId": dataset_id, "dataId": data_id})
        if found is None or found[0] != dataset_id:
            return httpx.Response(404, json={"detail": f"Data ({data_id}) not found. [DataNotFoundError]"})
        return httpx.Response(200, content=found[1].encode(), headers={"Content-Type": "text/plain"})

    return answer


HELD = {
    DOC_M: (DATASETS[MEMBER], "Prefers dark mode"),
    DOC_W: (DATASETS[WORKSPACE], "We deploy on Thursdays."),
    DOC_X: ("d0000000-0000-4000-8000-000000000099", "another workspace's"),
}


@pytest.mark.asyncio
async def test_get_reads_the_raw_text_from_a_dataset_the_member_may_see(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _cognee(data=_items(HELD)))
    got = await memory.get(CTX, DOC_W.upper())
    assert (got.item.id, got.item.text, got.item.scope, got.versions) == (
        DOC_W,
        "We deploy on Thursdays.",
        "workspace",
        (),
    )
    assert f"/api/v1/datasets/{DATASETS[WORKSPACE]}/data/{DOC_W}/raw" in sent.paths()
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, DOC_X)
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX.model_copy(update={"shares": False}), DOC_W)
    count = len(sent.requests)
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "../../datasets")
    assert len(sent.requests) == count


@pytest.mark.asyncio
async def test_forget_deletes_the_data_item_and_only_a_manager_a_workspace_one(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _cognee(data=_items(HELD)))
    assert await memory.forget(CTX, DOC_M) == 1
    deleted = sent.requests[-1]
    assert (deleted.method, deleted.url.path) == ("DELETE", f"/api/v1/datasets/{DATASETS[MEMBER]}/data/{DOC_M}")
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, DOC_W)
    assert sent.requests[-1].method == "GET"
    assert await memory.forget(CTX.model_copy(update={"manages_workspace": True}), DOC_W) == 1
    assert sent.requests[-1].url.path == f"/api/v1/datasets/{DATASETS[WORKSPACE]}/data/{DOC_W}"


@pytest.mark.asyncio
async def test_a_delete_that_found_nothing_is_not_found(make_provider: Make) -> None:
    def data(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200, json={"status": "not_found"})
        return httpx.Response(200, content=b"gone meanwhile")

    memory, _ = _make(make_provider, _cognee(data=data))
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, DOC_M)


@pytest.mark.asyncio
async def test_feedback_and_filters_are_refused_before_any_call(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _cognee())
    with pytest.raises(CapabilityNotSupportedError):
        await memory.confirm(CTX, DOC_M)
    with pytest.raises(CapabilityNotSupportedError):
        await memory.flag(CTX, DOC_M, "stale")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.search(CTX, "q", limit=1, filters=SearchFilters(since=datetime(2026, 1, 1, tzinfo=UTC)))
    assert not sent.requests


@pytest.mark.asyncio
async def test_erase_deletes_the_workspaces_datasets_and_no_others(make_provider: Make) -> None:
    listing = {
        "otari__ws-1": "id-1",
        "otari__ws-1__mem-1": "id-2",
        "otari__ws-10": "id-3",
        "otari__ws-10__mem-1": "id-4",
        "otari__ws-1x": "id-5",
        "main_dataset": "id-6",
    }

    def delete(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("id-2"):
            return httpx.Response(404, json={"message": "Dataset (id-2) not found."})
        return httpx.Response(200)

    memory, sent = _make(make_provider, _cognee(datasets=listing, **{"/datasets/id": delete}))
    await memory.erase("ws-1")
    assert [r.url.path for r in sent.requests if r.method == "DELETE"] == [
        "/api/v1/datasets/id-1",
        "/api/v1/datasets/id-2",
    ]


@pytest.mark.asyncio
async def test_erase_forgets_the_datasets_it_found(make_provider: Make) -> None:
    memory, sent = _make(
        make_provider, _cognee(DATASETS, search=_per_dataset({}), **{"/datasets/d": lambda r: httpx.Response(200)})
    )
    await memory.search(CTX, "q", limit=1)
    await memory.erase("ws-1")
    await memory.search(CTX, "q", limit=1)
    assert sent.paths().count("/api/v1/datasets") == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "status", "tag"),
    [
        (
            httpx.Response(403, json={"detail": "Request owner does not have permission [PermissionDeniedError]"}),
            403,
            "PermissionDeniedError",
        ),
        (httpx.Response(422, json={"detail": "bad code query", "code": "invalid_argument"}), 422, "invalid_argument"),
        (httpx.Response(402, json={"error": "Token budget exhausted", "detail": "secret text"}), 402, "http_402"),
        (httpx.Response(401, json={"detail": "Authentication required [see the docs]"}), 401, "http_401"),
        (httpx.Response(500, text="<html>Internal error</html>"), 500, "http_500"),
    ],
)
async def test_errors_carry_a_code_like_tag_and_never_cognees_message(
    make_provider: Make, answer: httpx.Response, status: int, tag: str
) -> None:
    memory, _ = _make(make_provider, lambda r: answer)
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert (raised.value.status, raised.value.tag) == (status, tag)
    assert "permission" not in str(raised.value) and "secret" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hit",
    [
        {"text": "no document"},
        {"document_id": DOC_W, "text": 3},
        {"document_id": 7, "text": "id not a string"},
        {"document_id": "not-a-uuid", "text": "id not a uuid"},
        {"document_id": DOC_W, "text": "bad score", "score": "close"},
        {"document_id": DOC_W, "text": "bad date", "created_at": "yesterday"},
    ],
)
async def test_a_wrong_shape_is_an_unexpected_response(make_provider: Make, hit: dict[str, Any]) -> None:
    memory, _ = _make(make_provider, _cognee(search=_per_dataset({DATASETS[WORKSPACE]: [hit]})))
    with pytest.raises(ProviderError) as raised:
        await memory.search(Context(workspace_id="ws-1"), "q", limit=1)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
@pytest.mark.parametrize("listing", [{"datasets": []}, [{"id": 1, "name": "otari__ws-1"}], ["otari__ws-1"]])
async def test_a_wrong_listing_is_an_unexpected_response(make_provider: Make, listing: Any) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json=listing))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
async def test_a_body_that_is_not_json_is_an_invalid_response(make_provider: Make) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, text="<html>"))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert raised.value.tag == "invalid_response"


@pytest.mark.asyncio
async def test_probe_lists_the_datasets_with_the_key(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json=[]))
    assert await memory.capabilities() == frozenset({Capability.MEMBER_SCOPE}) and not sent.requests
    assert await memory.probe() == frozenset({Capability.MEMBER_SCOPE})
    assert sent.paths() == ["/api/v1/datasets"] and sent.requests[0].headers["X-Api-Key"] == "c-key"
    refused = httpx.Response(401, json={"detail": "Unauthorized"})
    memory, _ = _make(make_provider, lambda r: refused)
    with pytest.raises(ProviderError) as broken:
        await memory.probe()
    assert (broken.value.status, broken.value.tag) == (401, "http_401")
