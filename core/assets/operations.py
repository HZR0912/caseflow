"""Single source for allowlisted asset tool inputs and stage classification."""

from pydantic import Field

from core.graph.contracts import StrictModel


class AssetCondition(StrictModel):
    snapshot_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    person_id: str = Field(min_length=1, max_length=100)
    resource_id: str = Field(min_length=1, max_length=210)
    expected_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_account_id: str = Field(min_length=1, max_length=100)


class TransferAsset(AssetCondition):
    receiver_account_id: str = Field(min_length=1, max_length=100)
    receiver_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class RebindAsset(TransferAsset):
    case_digest: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )


class UnbindAsset(AssetCondition):
    case_digest: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )


class SingleSeatCondition(UnbindAsset):
    """Internal case arguments; no public workflow request can select this template."""

    case_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class SingleSeatRebind(RebindAsset, SingleSeatCondition):
    case_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    receiver_version: str = Field(pattern=r"^[0-9a-f]{64}$")


SEAT_REBIND = "money.rebind_seat"
SEAT_UNBIND = "money.unbind_seat"
SINGLE_SEAT_OPERATIONS = {SEAT_REBIND: SingleSeatRebind, SEAT_UNBIND: SingleSeatCondition}


class AdjustPermission(AssetCondition):
    permission: str = Field(pattern=r"^(read|write)$")


class RestoreAsset(AssetCondition):
    source_key: str = Field(pattern=r"^cf7:[0-9a-f]{64}$")
    source_request_id: str = Field(min_length=1, max_length=100)


class GrantMember(AdjustPermission):
    repo_id: str = Field(min_length=1, max_length=100)
    department_id: str = Field(min_length=1, max_length=100)
    expires_at: str


ASSET_SCHEMAS = {
    "code.transfer_owner": TransferAsset,
    "ticket.transfer_assignee": TransferAsset,
    "code.revoke_member": AssetCondition,
    "code.adjust_permission": AdjustPermission,
    "code.grant_member": GrantMember,
    SEAT_UNBIND: UnbindAsset,
    SEAT_REBIND: RebindAsset,
    "identity.soft_disable": AssetCondition,
    **{s + ".restore_asset": RestoreAsset for s in ("identity", "code", "ticket", "money")},
}
FOUNDATION_ACTIONS = {"code.transfer_owner", "ticket.transfer_assignee"}


class AssetChoice(StrictModel):
    operation: str
    arguments: dict


class AssetWorkflowRequest(StrictModel):
    actions: list[AssetChoice] = Field(min_length=2, max_length=20)
    auto_execute: bool = False
    confirmed_plan_digest: str | None = None
    auto_confirmation: str | None = None


class McpReply(StrictModel):
    status: int = Field(ge=100, le=599)
    body: dict
    headers: dict[str, str]
