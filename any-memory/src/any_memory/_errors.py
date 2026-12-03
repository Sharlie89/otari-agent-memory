"""The errors any_memory raises.

None of them carries a response body, a URL or a credential: a host logs and
returns these, and what a provider answers is a workspace's memory.
"""

import re
from typing import Any

_TAG = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def safe_tag(value: Any) -> str | None:
    """A provider's error code when it looks like one, else ``None``, so no body text reaches an error."""
    return value if isinstance(value, str) and _TAG.fullmatch(value) else None


class AnyMemoryError(Exception):
    """Base of every error any_memory raises."""


class ProviderError(AnyMemoryError):
    """The provider failed the call, or could not be reached."""

    def __init__(self, provider: str, status: int | None, tag: str) -> None:
        self.provider = provider
        self.status = status
        self.tag = tag
        detail = tag if status is None else f"{tag}, HTTP {status}"
        super().__init__(f"{provider} memory call failed ({detail})")


class ItemNotFoundError(ProviderError):
    """The provider has no such item that the call's member may see."""


class MissingToolError(ProviderError):
    """An MCP server does not list tools a call or a mapping needs.

    ``tools`` names them as Otari or the operator wrote them, never as the server answered.
    """

    def __init__(self, provider: str, tools: list[str]) -> None:
        super().__init__(provider, None, "missing_tool")
        self.tools = tuple(tools)


class CapabilityNotSupportedError(AnyMemoryError):
    """The call needs a capability the provider does not declare."""

    def __init__(self, provider: str, capability: str) -> None:
        self.provider = provider
        self.capability = capability
        super().__init__(f"{provider} does not support {capability}")


class MissingSettingError(AnyMemoryError):
    """The provider needs a setting, such as a base URL, that was not passed."""

    def __init__(self, provider: str, setting: str) -> None:
        self.provider = provider
        self.setting = setting
        super().__init__(f"{provider} needs {setting}: pass {setting}=")


class UnsupportedSettingError(AnyMemoryError):
    """A setting the provider does not take. Refused rather than dropped, so no setting is lost silently."""

    def __init__(self, provider: str, setting: str) -> None:
        self.provider = provider
        self.setting = setting
        super().__init__(f"{provider} does not take the setting {setting!r}")


class InvalidSettingError(AnyMemoryError):
    """A setting the provider takes, with a value it refuses. ``reason`` names what is wrong, never the value."""

    def __init__(self, provider: str, setting: str, reason: str) -> None:
        self.provider = provider
        self.setting = setting
        self.reason = reason
        super().__init__(f"{provider} setting {setting} is invalid: {reason}")


class UnsupportedProviderError(AnyMemoryError):
    """A provider name this package does not serve."""

    def __init__(self, provider: str, supported: list[str]) -> None:
        self.provider = provider
        self.supported = supported
        super().__init__(f"unknown memory provider {provider!r}; supported: {', '.join(supported)}")
