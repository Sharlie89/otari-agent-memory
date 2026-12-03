"""One interface to agent memory providers.

from any_memory import AnyMemory, Context

async with AnyMemory.create("otari-protocol", api_base="https://memory.example.com", api_key="...") as memory:
    items = await memory.search(Context(workspace_id="w1", member_id="m1"), "deploy process", limit=5)
"""

# The library's own version, bumped in the PR that changes the library. Set
# before the imports: ``_http`` reads it while this package is still importing.
__version__ = "0.3.0"

from any_memory._api import DEFAULT_TIMEOUT, AnyMemory
from any_memory._errors import (
    AnyMemoryError,
    CapabilityNotSupportedError,
    InvalidSettingError,
    ItemNotFoundError,
    MissingSettingError,
    MissingToolError,
    ProviderError,
    UnsupportedProviderError,
    UnsupportedSettingError,
)
from any_memory._types import (
    Capability,
    Context,
    FeedbackReceipt,
    FlagReason,
    Item,
    ItemKind,
    ItemScope,
    ItemWithHistory,
    ProviderMetadata,
    Receipt,
    SearchFilters,
    Write,
    WriteState,
)
from any_memory.providers._mcp_mapping import McpMapping

__all__ = [
    "DEFAULT_TIMEOUT",
    "AnyMemory",
    "AnyMemoryError",
    "Capability",
    "CapabilityNotSupportedError",
    "Context",
    "FeedbackReceipt",
    "FlagReason",
    "InvalidSettingError",
    "Item",
    "ItemKind",
    "ItemNotFoundError",
    "ItemScope",
    "ItemWithHistory",
    "McpMapping",
    "MissingSettingError",
    "MissingToolError",
    "ProviderError",
    "ProviderMetadata",
    "Receipt",
    "SearchFilters",
    "UnsupportedProviderError",
    "UnsupportedSettingError",
    "Write",
    "WriteState",
    "__version__",
]
