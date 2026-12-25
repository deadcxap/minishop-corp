"""Validate the legacy SDK session factory once at the integration boundary."""

from collections.abc import Callable

from bot.infra import events
from bot.plugins.spec import PluginContext
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ..operation_worker import OperationWorker
from ..reconciliation_worker import run_reconciliation
from ..storage.schema import Membership
from .contracts import ContractHost


def sessions_for(context: PluginContext) -> Callable[[], AsyncSession]:
    factory = context.require_session_factory()

    def session() -> AsyncSession:
        value = factory()
        if not isinstance(value, AsyncSession):
            raise TypeError("Minishop must provide an AsyncSession factory")
        return value

    return session


def setup_resume_listener(context: PluginContext) -> None:
    """3.9.1 emits after commit. Older hosts still have the shared sweep."""
    event_name = getattr(events, "SUBSCRIPTION_RESUMED", None)
    if not event_name or context.session_factory is None:
        return
    sessions = sessions_for(context)

    async def on_resume(name: str, payload: dict[str, object]) -> None:
        user_id = payload.get("user_id")
        if not isinstance(user_id, int):
            return
        # Wake normal dispatch only. The worker revalidates the current membership,
        # version and pause under its usual locks before changing any entitlement.
        async with sessions() as session, session.begin():
            await session.execute(
                update(Membership)
                .where(Membership.current_user_id == user_id, Membership.state == "active")
                .values(scheduled_version=None)
            )

    events.subscribe(event_name, on_resume)


async def run_operations(context: PluginContext) -> None:
    await OperationWorker(ContractHost(context.require_subscription_service())).run(
        sessions_for(context)
    )


async def run_reconciliation_task(context: PluginContext) -> None:
    await run_reconciliation(sessions_for(context))
