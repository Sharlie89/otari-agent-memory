"""Memory's refusals, each with its HTTP status. No message carries what an agent wrote."""

from fastapi import status

from gateway.exceptions import (
    TenancyConflictError,
    TenancyError,
    TenancyForbiddenError,
    TenancyNotFoundError,
    TenancyValidationError,
)

SEALING_UNAVAILABLE = "Memory can't store anything right now. Try again later."
MODEL_UNAVAILABLE = "Memory can't search or store right now. Try again later."
RANKING_UNAVAILABLE = "Memory can't search right now. Try again later."
BACKEND_UNAVAILABLE = "Memory can't answer right now. Try again later."
BUDGET_EXCEEDED = (
    "Memory's provider is not called while a budget that pays for it is used up. It answers again once the budget "
    "resets or is raised."
)
NOT_SUPPORTED = "This workspace's memory does not support {capability}."
GUARDRAIL_REFUSED = "Your organization's guardrails do not let memory keep that."
FORGOTTEN = "That is something you asked memory to forget, so it is not kept again."
MEMORY_OFF = (
    "Memory is off for this workspace. Its organization's owners or admins, and then the workspace's, can turn it on."
)
WORKSPACE_SCOPE_OFF = "Shared workspace memory is off for this workspace. Use the member scope instead."
ENTRY_NOT_FOUND = "No memory entry with that id."
ENTRY_NOT_CURRENT = (
    "That entry is an earlier version or has been retired, so it cannot be confirmed or flagged. "
    "Search memory for its current version."
)
PROPOSAL_NOT_FOUND = "No proposal waiting for review with that id."
READ_ONLY = "Workspace viewers can search memory but not change it."
NOT_A_MEMBER = "Memory is for workspace members, and this key names none of its workspace."
NO_READ_SCOPE = "This API key lacks the 'memory:read' scope, which memory's tools and automatic recall require."
NO_WRITE_SCOPE = "This API key lacks the 'memory:write' scope, which changing memory requires."
NOT_YOURS = "Only the entry's author, its owner or a workspace admin can forget it."
TOO_LONG = "That is longer than memory keeps. Shorten it to {limit} characters."
REFUSED = "Memory does not keep {what}. Remove it and propose again."
APPROVAL_REFUSED = "Memory does not keep {what}, so this proposal cannot be approved. Discard it instead."

WHAT = {
    "credential": "credentials or secrets",
    "private_key": "private keys",
    "email_address": "email addresses",
    "card_number": "card numbers",
}


class MemorySealingUnavailableError(TenancyError):
    """No data key could be made or opened, so nothing is stored: memory never keeps text unsealed."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    def __init__(self) -> None:
        super().__init__(SEALING_UNAVAILABLE)


class MemoryModelUnavailableError(TenancyError):
    """The embedding model is not configured or did not answer, so nothing is searched or stored."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    def __init__(self) -> None:
        super().__init__(MODEL_UNAVAILABLE)


class MemoryRankingUnavailableError(TenancyError):
    """The ranker, in this process or a memory service, did not answer, so nothing is searched or recalled."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    def __init__(self) -> None:
        super().__init__(RANKING_UNAVAILABLE)


class MemoryUnavailableError(TenancyError):
    """The workspace's memory backend did not answer, or refused in words Otari does not pass on."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    def __init__(self) -> None:
        super().__init__(BACKEND_UNAVAILABLE)


class MemoryBudgetExceededError(TenancyError):
    """A priced call to the workspace's memory provider was not made: a budget that would pay for it is used up."""

    status_code = status.HTTP_403_FORBIDDEN
    error_code = "budget_exceeded"

    def __init__(self) -> None:
        super().__init__(BUDGET_EXCEEDED)


class MemoryNotSupportedError(TenancyValidationError):
    """The call needs something the workspace's memory backend does not do, such as search filters."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT

    def __init__(self, capability: str) -> None:
        super().__init__(NOT_SUPPORTED.format(capability=capability.replace("_", " ")))
        self.capability = capability


class MemoryGuardrailRefusedError(TenancyForbiddenError):
    """A member's own write a mandated guardrail refused, to a memory Otari does not run. Names no guardrail."""

    def __init__(self) -> None:
        super().__init__(GUARDRAIL_REFUSED)


class MemoryForgottenError(TenancyConflictError):
    """A member's own write of what they forgot, to a memory Otari does not run, while its tombstone lasts."""

    def __init__(self) -> None:
        super().__init__(FORGOTTEN)


class MemoryOffError(TenancyForbiddenError):
    """The workspace has not turned memory on."""

    def __init__(self) -> None:
        super().__init__(MEMORY_OFF)


class WorkspaceScopeOffError(TenancyForbiddenError):
    """The workspace keeps member memory but not the shared one."""

    def __init__(self) -> None:
        super().__init__(WORKSPACE_SCOPE_OFF)


class MemoryEntryNotFoundError(TenancyNotFoundError):
    """No entry with that id that this caller may see: another member's or workspace's reads the same."""

    def __init__(self) -> None:
        super().__init__(ENTRY_NOT_FOUND)


class MemoryEntryNotCurrentError(TenancyConflictError):
    """A signal on an entry version recall no longer serves, which would otherwise bring it back."""

    def __init__(self) -> None:
        super().__init__(ENTRY_NOT_CURRENT)


class MemoryProposalNotFoundError(TenancyNotFoundError):
    """No shared proposal waiting for review with that id: another workspace's, or a member's own, reads the same."""

    def __init__(self) -> None:
        super().__init__(PROPOSAL_NOT_FOUND)


class MemoryReadOnlyError(TenancyForbiddenError):
    """A workspace viewer may recall but not propose, confirm, flag or forget."""

    def __init__(self) -> None:
        super().__init__(READ_ONLY)


class MemoryWriteScopeMissingError(TenancyForbiddenError):
    """The caller's role may change memory, but the API key it called with lacks memory:write."""

    def __init__(self) -> None:
        super().__init__(NO_WRITE_SCOPE)


class NotYoursToForgetError(TenancyForbiddenError):
    """The caller may recall the entry but not remove it."""

    def __init__(self) -> None:
        super().__init__(NOT_YOURS)


class MemoryTooLongError(TenancyValidationError):
    """A proposal longer than ``memory_entry_max_length``."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT

    def __init__(self, limit: int) -> None:
        super().__init__(TOO_LONG.format(limit=limit))


class MemoryRefusedError(TenancyValidationError):
    """A proposal carrying something memory does not keep. The message names its kind, never the match."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT

    def __init__(self, finding: str) -> None:
        super().__init__(REFUSED.format(what=WHAT.get(finding, "that")))
        self.finding = finding


class MemoryApprovalRefusedError(TenancyValidationError):
    """A held proposal carrying something memory does not keep, which no admin's word lets in. Names its kind only."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT

    def __init__(self, finding: str) -> None:
        super().__init__(APPROVAL_REFUSED.format(what=WHAT.get(finding, "that")))
        self.finding = finding


class MemoryToolsRefusedError(TenancyForbiddenError):
    """A request asked for memory's tools, and its caller cannot have them. The message says why."""


PROVIDER_NOT_FOUND = "No memory provider with that id."
PROVIDER_IN_USE = (
    "{name} is chosen by {organizations} organization(s) and {workspaces} workspace(s). "
    "Have them choose another provider, or switch it off instead, before removing it."
)
PROVIDER_IS_DEFAULT = "{name} is the deployment's default memory provider. Make another the default first."
PROVIDER_CHOICE_LOCKED = (
    "This workspace's organization chooses its memory provider. Its owners or admins can let workspaces choose."
)
ORGANIZATION_PROVIDERS_OFF = "This deployment does not let organizations connect memory providers of their own."
SWITCHES_UNSUPPORTED = "{provider} does not support {switches}, so they cannot be changed for this workspace."


class MemoryProviderNotFoundError(TenancyNotFoundError):
    """No stored memory provider has this id."""

    def __init__(self) -> None:
        super().__init__(PROVIDER_NOT_FOUND)


class InvalidMemoryProviderError(TenancyValidationError):
    """A memory provider, or a level's choice of one, could not work as configured. The message says what."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT


class MemoryProviderConflictError(TenancyConflictError):
    """The provider's name is taken, or another became the default at the same moment."""


class MemoryProviderInUseError(TenancyConflictError):
    """A provider some organization or workspace chose, or the deployment's default, cannot be removed."""

    def __init__(self, name: str, *, organizations: int = 0, workspaces: int = 0, is_default: bool = False) -> None:
        if is_default:
            super().__init__(PROVIDER_IS_DEFAULT.format(name=name))
        else:
            super().__init__(PROVIDER_IN_USE.format(name=name, organizations=organizations, workspaces=workspaces))


class MemoryProviderChoiceLockedError(TenancyForbiddenError):
    """The workspace's organization does not let its workspaces choose a memory provider."""

    def __init__(self) -> None:
        super().__init__(PROVIDER_CHOICE_LOCKED)


class OrganizationMemoryProvidersOffError(TenancyForbiddenError):
    """The deployment does not let organizations connect memory providers of their own."""

    def __init__(self) -> None:
        super().__init__(ORGANIZATION_PROVIDERS_OFF)


class MemorySwitchesUnsupportedError(TenancyValidationError):
    """A change to switches the workspace's memory provider does not support. Names the switches."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT

    def __init__(self, provider: str, switches: list[str]) -> None:
        super().__init__(SWITCHES_UNSUPPORTED.format(provider=provider, switches=", ".join(switches)))
        self.switches = switches


MOVES_UNCONFIRMED = (
    "This change moves {workspaces} workspace(s) to another memory provider, {with_memory} of them holding memory. "
    "Preview its impact, then apply it with moves set to all, or to keep_existing to pin those holding memory "
    "where they are."
)


class MemoryProviderMovesUnconfirmedError(TenancyConflictError):
    """A change that moves workspaces to another memory provider, sent without saying how to apply it."""

    def __init__(self, workspaces: int, with_memory: int) -> None:
        super().__init__(MOVES_UNCONFIRMED.format(workspaces=workspaces, with_memory=with_memory))


class MemoryExperimentInvalidError(TenancyValidationError):
    """An experiment that cannot start as asked. The message says what to change."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
