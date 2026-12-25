"""Minishop 3.9 pauses. The caller holds the account lock throughout the operation."""

from bot.services.subscription_service import SubscriptionService
from db.dal import account_cleanup_dal, subscription_dal
from db.models import Subscription, User
from sqlalchemy.ext.asyncio import AsyncSession

from .access_types import AccessError, AccessFailure, AccessState


def suspended_id(user: User) -> int | None:
    # On 3.9 the deferred property must have been loaded by lock_user_by_id.
    value = getattr(user, "suspended_subscription_id", None)
    return int(value) if value is not None else None


async def preserve_pause(
    session: AsyncSession,
    service: SubscriptionService,
    user: User,
    subscription_id: int,
    *,
    replacing_source: str | None = None,
) -> Subscription:
    """Confirm the exact current identity. Repair an interrupted or overwritten pause."""
    row = await subscription_dal.get_subscription_by_id_for_update(session, subscription_id)
    if row is None:
        raise AccessError(AccessFailure.SUBSCRIPTION_MISSING)
    state = AccessState.model_validate(row)
    if (
        state.suspended_at is None
        or state.user_id != user.user_id
        or state.panel_user_uuid != user.panel_user_uuid
        or not state.panel_subscription_uuid
        or (replacing_source is not None and row.tariff_binding_note != replacing_source)
        or await account_cleanup_dal.panel_identity_is_shared(
            session, state.user_id, state.panel_user_uuid
        )
    ):
        raise AccessError(AccessFailure.SUBSCRIPTION_SUSPENDED)

    async def panel_status() -> str:
        snapshot = await service._get_panel_user_for_entitlement_verification(state.panel_user_uuid)
        if (
            not snapshot
            or (snapshot.get("subscriptionUuid") or snapshot.get("shortUuid"))
            != state.panel_subscription_uuid
            or not snapshot.get("status")
        ):
            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
        return str(snapshot["status"])

    # Minishop commits the pause intent before disabling the profile. Older Corp
    # versions could also set ACTIVE while both suspension fields were still set.
    if await panel_status() != "DISABLED":
        await service.panel_service.update_user_status_on_panel(state.panel_user_uuid, False)
        if await panel_status() != "DISABLED":
            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
    if state.is_active or row.status_from_panel != "DISABLED":
        await subscription_dal.update_subscription(
            session, subscription_id, {"is_active": False, "status_from_panel": "DISABLED"}
        )
    return row
