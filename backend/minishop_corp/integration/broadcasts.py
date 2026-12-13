"""Per-process service decoration through PluginContext's service container.

The v1 AudienceProvider catalog is static and cannot resolve a new database-backed
target in another worker. This adapter delegates native targets/providers and
resolves only our namespace from durable plugin data. No core class, global method,
route, delivery queue or core table is modified.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING, Protocol, cast, runtime_checkable
from uuid import UUID

from aiohttp import web
from bot.app.web.context import set_service_context
from bot.plugins.spec import PluginContext
from bot.services.audience_segmentation import (
    AudienceDefinition,
    AudienceNotFoundError,
    AudienceProvider,
    AudienceSegmentationService,
)
from db.models import User
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from ..broadcasts import CONTRACT_PREFIX, PREFIX, SELECTION_PREFIX, contract_target, parse_target
from ..storage.schema import BroadcastAudience, Contract, Membership
from .worker import sessions_for

if TYPE_CHECKING:
    # This type is only shipped by Minishop versions with device platform audiences.
    from bot.services.device_platform_audiences import (  # type: ignore[import, unused-ignore]
        PlatformGroup,
    )

type _PlatformGroups = dict[str, PlatformGroup]
type _CorporateTargets = dict[str, tuple[AudienceDefinition, list[UUID] | None]]


class _AudienceExclusions(Protocol):
    async def excluded_ids_by_target(
        self, session: AsyncSession, target: str | None = None
    ) -> dict[str, set[int]]: ...

    async def user_exclusions(self, session: AsyncSession, user_id: int) -> set[str]: ...


@runtime_checkable
class _UserAudiences(Protocol):
    async def user_audiences(self, user_id: int) -> list[str]: ...


@runtime_checkable
class _PlatformAudiences(Protocol):
    async def platform_groups(self, *, user_id: int | None = None) -> _PlatformGroups: ...

    def audiences(self, platforms: _PlatformGroups | None = None) -> list[AudienceDefinition]: ...

    async def counts(self, platforms: _PlatformGroups | None = None) -> dict[str, int | None]: ...


@runtime_checkable
class _ContentAudiences(_PlatformAudiences, Protocol):
    """The audience service contract introduced by Minishop 3.9."""

    async def platform_groups(
        self, *, user_id: int | None = None, targets: tuple[str, ...] = ()
    ) -> _PlatformGroups: ...

    async def counts(
        self, platforms: _PlatformGroups | None = None, *, local_only: bool = False
    ) -> dict[str, int | None]: ...

    async def saved_audiences(self) -> list[AudienceDefinition]: ...

    async def validate_content_targets(self, targets: Sequence[str]) -> list[str]: ...

    async def matching_content_targets(self, user_id: int, targets: set[str]) -> set[str]: ...


def _audience_exclusions() -> _AudienceExclusions | None:
    # This native DAL first appears in 3.8.5. Only its absence is optional;
    # import/query failures must propagate rather than allow excluded recipients.
    module = "db.dal.broadcast_audience_dal"
    return cast(_AudienceExclusions, import_module(module)) if find_spec(module) else None


async def _excluded_ids(session: AsyncSession, target: str | None = None) -> dict[str, set[int]]:
    dal = _audience_exclusions()
    return {} if dal is None else await dal.excluded_ids_by_target(session, target)


class CorporateAudienceService(AudienceSegmentationService):
    def __init__(
        self, native: AudienceSegmentationService, sessions: Callable[[], AsyncSession]
    ) -> None:
        super().__init__(
            native.session_factory, panel_service=native.panel_service, tariffs=native.tariffs
        )
        self.native = native
        self._platform_native = native if isinstance(native, _PlatformAudiences) else None
        self._content_native = native if isinstance(native, _ContentAudiences) else None
        self.sessions = sessions
        self.catalog: list[AudienceDefinition] = []

    def register_provider(self, provider: AudienceProvider) -> None:
        if provider.target.strip().lower().startswith(PREFIX):
            raise ValueError("Corporate audience namespace is reserved")
        self.native.register_provider(provider)

    def unregister_provider(self, target: str) -> bool:
        return self.native.unregister_provider(target)

    def has_target(self, target: str) -> bool:
        normalized = target.strip().lower()
        if normalized.startswith(PREFIX):
            return parse_target(normalized) is not None
        return self.native.has_target(target)

    def is_target_available(self, target: str) -> bool:
        normalized = target.strip().lower()
        if normalized.startswith(PREFIX):
            # Synchronous discovery is advisory; the async resolver always checks
            # all contracts again, including before native scheduled delivery.
            return parse_target(normalized) is not None
        return self.native.is_target_available(target)

    async def platform_groups(
        self, *, user_id: int | None = None, targets: tuple[str, ...] = ()
    ) -> _PlatformGroups:
        if self._content_native is not None:
            return await self._content_native.platform_groups(user_id=user_id, targets=targets)
        if self._platform_native is None:
            return {}
        try:
            return await self._platform_native.platform_groups(user_id=user_id)
        finally:
            if user_id is None:
                # The native route reads the catalog immediately after this call, even if
                # the panel inventory failed. Publish it after the last awaited I/O.
                async with self.sessions() as session:
                    corporate = await self._corporate_targets(session)
                self.catalog = [definition for definition, _ in corporate.values()]

    def audiences(self, platforms: _PlatformGroups | None = None) -> list[AudienceDefinition]:
        native = (
            self.native.audiences()
            if self._platform_native is None
            else self._platform_native.audiences(platforms)
        )
        return [*native, *self.catalog]

    async def saved_audiences(self) -> list[AudienceDefinition]:
        if self._content_native is None:
            return []
        native = await self._content_native.saved_audiences()
        # Local-only discovery skips device loading. Read the corporate catalog
        # through the async discovery hook so a cold process can list it too.
        async with self.sessions() as session:
            corporate = await self._corporate_targets(session)
        return [*native, *(definition for definition, _ in corporate.values())]

    async def validate_content_targets(self, targets: Sequence[str]) -> list[str]:
        if self._content_native is None:
            raise NotImplementedError("Native content audiences require Minishop 3.9.0")
        normalized = list(dict.fromkeys(target.strip().lower() for target in targets))
        native = [target for target in normalized if not target.startswith(PREFIX)]
        corporate = [target for target in normalized if target.startswith(PREFIX)]
        await self._content_native.validate_content_targets(native)
        if corporate:
            async with self.sessions() as session:
                for target in corporate:
                    ids = await self._stored_contract_ids(session, target)
                    if await session.scalar(self._contract_count(ids)) != len(set(ids)):
                        raise AudienceNotFoundError(target)
        return normalized

    async def matching_content_targets(self, user_id: int, targets: set[str]) -> set[str]:
        if self._content_native is None:
            raise NotImplementedError("Native content audiences require Minishop 3.9.0")
        native = {target for target in targets if not target.startswith(PREFIX)}
        matched = await self._content_native.matching_content_targets(user_id, native)
        corporate = targets - native
        if not corporate:
            return matched
        dal = _audience_exclusions()
        if dal is None:
            raise RuntimeError("Native content audiences require the audience exclusions DAL")
        async with self.sessions() as session:
            excluded = await dal.user_exclusions(session, user_id)
            for target in corporate - excluded:
                try:
                    ids = await self._stored_contract_ids(session, target)
                except AudienceNotFoundError:
                    # A published item can outlive a contract or selection.
                    continue
                # Check the whole selection and current membership in a single snapshot.
                query = self._members(ids, set()).where(
                    User.user_id == user_id,
                    self._contract_count(ids).scalar_subquery() == len(set(ids)),
                )
                if await session.scalar(query) is not None:
                    matched.add(target)
        return matched

    async def user_audiences(self, user_id: int) -> list[str]:
        # The original instance owns native settings and registered providers.
        # Discovery includes excluded groups so administrators can include users again.
        if not isinstance(self.native, _UserAudiences):
            raise NotImplementedError("Native user audience discovery requires Minishop 3.8.5")
        targets = set(await self.native.user_audiences(user_id))
        async with self.sessions() as session:
            joined = set(
                await session.scalars(
                    select(Membership.contract_id)
                    .join(User, User.user_id == Membership.current_user_id)
                    .where(
                        Membership.current_user_id == user_id,
                        Membership.state == "active",
                        User.is_banned.is_(False),
                    )
                )
            )
            if joined:
                available = set(await session.scalars(select(Contract.id)))
                joined &= available
                targets.update(contract_target(identifier) for identifier in joined)
                # Read durable selections directly, including in a cold worker.
                # A selection with any deleted contract cannot accept a broadcast.
                for selection in await session.scalars(select(BroadcastAudience)):
                    identifiers = {UUID(value) for value in selection.contract_ids}
                    if len(identifiers) > 1 and identifiers <= available and identifiers & joined:
                        targets.add(SELECTION_PREFIX + selection.id.hex)
        return sorted(targets)

    @staticmethod
    def _members(identifiers: list[UUID], excluded: set[int]) -> Select[tuple[int]]:
        return (
            select(User.user_id)
            .join(Membership, Membership.current_user_id == User.user_id)
            .where(
                Membership.contract_id.in_(identifiers),
                Membership.state == "active",
                User.is_banned.is_(False),
                User.user_id.not_in(excluded),
            )
            .distinct()
            .order_by(User.user_id)
        )

    async def resolve_user_ids(self, target: str) -> list[int]:
        normalized = target.strip().lower()
        if not normalized.startswith(PREFIX):
            return await self.native.resolve_user_ids(target)
        async with self.sessions() as session:
            ids = await self._stored_contract_ids(session, normalized)
            # Keep selected contracts alive until the recipient query completes.
            existing = await session.scalars(
                select(Contract.id)
                .where(Contract.id.in_(ids))
                .order_by(Contract.id)
                .with_for_update(read=True)
            )
            if set(existing) != set(ids):
                raise AudienceNotFoundError(normalized)
            excluded = await _excluded_ids(session, normalized)
            return list(await session.scalars(self._members(ids, excluded.get(normalized, set()))))

    @staticmethod
    def _contract_count(ids: list[UUID]) -> Select[tuple[int]]:
        return select(func.count()).select_from(Contract).where(Contract.id.in_(ids))

    @staticmethod
    async def _stored_contract_ids(session: AsyncSession, target: str) -> list[UUID]:
        parsed = parse_target(target)
        if parsed is None:
            raise AudienceNotFoundError(target)
        prefix, identifier = parsed
        if prefix == CONTRACT_PREFIX:
            return [identifier]
        selection = await session.get(BroadcastAudience, identifier)
        if selection is None or not selection.contract_ids:
            raise AudienceNotFoundError(target)
        return [UUID(value) for value in selection.contract_ids]

    async def counts(
        self, platforms: _PlatformGroups | None = None, *, local_only: bool = False
    ) -> dict[str, int | None]:
        if self._content_native is not None:
            counts = await self._content_native.counts(platforms, local_only=local_only)
        elif self._platform_native is not None:
            counts = await self._platform_native.counts(platforms)
        else:
            counts = await self.native.counts()
        async with self.sessions() as session:
            targets = await self._corporate_targets(session)
            excluded = await _excluded_ids(session)
            grouped = (
                await session.execute(
                    select(Membership.contract_id, func.count(Membership.id))
                    .join(User, User.user_id == Membership.current_user_id)
                    .where(Membership.state == "active", User.is_banned.is_(False))
                    .group_by(Membership.contract_id)
                )
            ).all()
            totals = {identifier: int(total) for identifier, total in grouped}

            async def count(target: str, identifiers: list[UUID]) -> int:
                removed = excluded.get(target, set())
                if not removed:
                    return sum(totals.get(identifier, 0) for identifier in identifiers)
                # Only audiences with exclusions need another query, like native
                # counts(). Use the same membership predicate as actual delivery.
                query = self._members(identifiers, removed).order_by(None).subquery()
                result = await session.scalar(select(func.count()).select_from(query))
                assert result is not None
                return result

            for target, (_, identifiers) in targets.items():
                counts[target] = await count(target, identifiers) if identifiers else None
        # Publish only a complete catalog. An unavailable database never becomes
        # an empty audience or a fabricated zero count.
        if self._content_native is None:
            self.catalog = [definition for definition, _ in targets.values()]
        return counts

    async def _corporate_targets(self, session: AsyncSession) -> _CorporateTargets:
        rows = await session.execute(
            select(Contract.id, Contract.name).order_by(Contract.name, Contract.id)
        )
        names = {identifier: name for identifier, name in rows}
        targets: _CorporateTargets = {
            contract_target(identifier): (
                self.definition(contract_target(identifier), name),
                [identifier],
            )
            for identifier, name in names.items()
        }
        for selection in await session.scalars(
            select(BroadcastAudience).order_by(BroadcastAudience.id)
        ):
            ids = [UUID(value) for value in selection.contract_ids]
            target = (
                contract_target(ids[0]) if len(ids) == 1 else SELECTION_PREFIX + selection.id.hex
            )
            if not ids or any(identifier not in names for identifier in ids):
                # The editor retains the saved target. resolve_user_ids rejects delivery.
                targets[target] = (
                    AudienceDefinition(
                        target=target,
                        label_key="minishop_corp_broadcast_unavailable",
                        fallback_label="Unavailable corporate audience",
                        order=600,
                        group_label_key="minishop_corp_broadcast_group",
                        group_fallback_label="Corporate subscriptions",
                    ),
                    None,
                )
            elif len(ids) > 1:
                label = " + ".join(names[identifier] for identifier in ids)
                targets[target] = (
                    self.definition(target, label if len(label) <= 240 else label[:239] + "…"),
                    ids,
                )
        return targets

    @staticmethod
    def definition(target: str, label: str) -> AudienceDefinition:
        return AudienceDefinition(
            target=target,
            label_key="minishop_corp_audience_" + target.removeprefix(PREFIX).replace(":", "_"),
            fallback_label=label,
            order=600,
            group_label_key="minishop_corp_broadcast_group",
            group_fallback_label="Corporate subscriptions",
            icon="shield",
        )


def setup_broadcasts(context: PluginContext) -> None:
    native = context.audience_segmentation_service
    # Auxiliary entrypoints need not provide the messaging services.
    if native is not None and not isinstance(native, CorporateAudienceService):
        context.services["audience_segmentation_service"] = CorporateAudienceService(
            native, sessions_for(context)
        )


def setup_broadcast_web(context: PluginContext, app: web.Application) -> None:
    # 3.8.1 copies this service to the webhook app, but omits it when building
    # the separate Mini App. Use the host context setter before routes start.
    service = context.audience_segmentation_service
    if service is not None:
        set_service_context(app, "audience_segmentation_service", service)
