"""Entitlements through Minishop services/DAL on the revision pinned in dev/minishop.json.

The caller owns the transaction, durable operation, membership/version checks and retry.
No method commits. A failed external confirmation is not a successful grant, and a DB
rollback cannot undo an HTTP write: retry the SAME persisted target after revalidation.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from importlib import import_module
from importlib.util import find_spec
from inspect import signature
from typing import Protocol, cast

from bot.plugins.spec import PluginContext
from bot.services.panel_tariff_tags import (
    configured_tariff_tags,
    panel_tariff_tag_for_key,
    plan_panel_tariff_tag,
)
from bot.services.subscription_service import SubscriptionService
from bot.services.subscription_service_impl.panel_identity import PanelUserCreateOptions
from bot.services.subscription_service_impl.squad_overrides import (
    detect_panel_manual_internal_squads,
    normalize_panel_internal_squad_uuids,
)
from config.settings import Settings
from config.tariffs_config import Tariff, default_currency_key_for_settings
from db.dal import subscription_dal, tariff_dal, user_dal
from db.dal import user_panel_squad_override_dal as squad_dal
from db.dal.user_reads_dal import get_user_by_id
from db.models import Subscription, User
from db.tariff_squad_sync import (
    remember_subscription_tariff_managed_squad_uuids,
    subscription_tariff_managed_squad_uuids,
)
from sqlalchemy.ext.asyncio import AsyncSession

from .access_types import (
    AccessError,
    AccessFailure,
    AccessState,
    DisabledAccess,
    PeriodAccess,
    TrialAccess,
    TrialLimits,
    panel_time,
)
from .billing import record_grant_opt_out, require_clear_billing
from .suspension import preserve_pause, suspended_id

SOURCE = "minishop-corp"
TRIAL_TERMS_MODULE = "bot.services.trial_terms"


class _AccountTrialTerms(Protocol):
    days: int
    traffic_gb: float
    premium_gb: float
    devices: int | None


class _TrialWelcome(Protocol):
    def welcome_premium_gb(self, settings: Settings) -> float: ...

    async def eligible_trial_welcome(
        self, session: AsyncSession, settings: Settings, user: User
    ) -> bool: ...


class AccessAdapter:
    def __init__(self, service: SubscriptionService) -> None:
        self.service = service

    @classmethod
    def from_context(cls, context: PluginContext) -> "AccessAdapter":
        return cls(context.require_subscription_service())

    async def read(self, session: AsyncSession, user_id: int) -> AccessState | None:
        row = await self._current(session, user_id)
        return AccessState.model_validate(row) if row is not None else None

    def prepare_trial(self, *, starts_at: datetime) -> TrialAccess:
        self._require_trial()
        return TrialAccess(
            starts_at, starts_at + timedelta(days=self.service.settings.TRIAL_DURATION_DAYS)
        )

    @property
    def trial_enabled(self) -> bool:
        settings = self.service.settings
        return settings.TRIAL_ENABLED and settings.TRIAL_DURATION_DAYS > 0

    async def prepare_departure(
        self, session: AsyncSession, user_id: int, *, starts_at: datetime
    ) -> TrialAccess | DisabledAccess:
        """Resolve login-specific terms once, under the departure's account lock."""
        if not self.trial_enabled:
            return DisabledAccess(starts_at)
        if find_spec(TRIAL_TERMS_MODULE) is None:
            return self.prepare_trial(starts_at=starts_at)
        user = await get_user_by_id(session, user_id)
        if user is None:
            raise AccessError(AccessFailure.USER_MISSING)
        resolve_terms = cast(
            Callable[[AsyncSession, Settings, User], Awaitable[_AccountTrialTerms]],
            import_module(TRIAL_TERMS_MODULE).account_trial_terms,
        )
        terms = await resolve_terms(session, self.service.settings, user)
        if terms.days <= 0:
            return DisabledAccess(starts_at)
        limits = TrialLimits(
            regular_bytes=max(0, int(terms.traffic_gb * 1024**3)),
            premium_bytes=(
                max(0, int(terms.premium_gb * 1024**3))
                if self.service._trial_premium_squad_uuids()
                else 0
            ),
            devices=terms.devices,
        )
        return TrialAccess(starts_at, starts_at + timedelta(days=terms.days), limits)

    async def validate_join(self, session: AsyncSession, user_id: int) -> None:
        await self._lock_user(session, user_id)
        await require_clear_billing(session, user_id)
        await self._require_supported_quotas(session, await self._current(session, user_id))

    async def reconcile_period(
        self, session: AsyncSession, user_id: int, target: PeriodAccess
    ) -> AccessState:
        """Read both sides under the account lock; only repair confirmed differences."""
        user = await self._lock_user(session, user_id, allow_pause=True)
        if (paused := suspended_id(user)) is not None:
            suspended = await preserve_pause(session, self.service, user, paused)
            return AccessState.model_validate(suspended)
        row = await self._current(session, user_id)
        await self._require_resolved_renewal(session, row)
        await self._require_supported_quotas(session, row)
        tariff = self._period_tariff(target.tariff_key)
        if row is not None and await self._period_matches(session, user, row, tariff, target):
            return AccessState.model_validate(row)
        return await self.assign_period(session, user_id, target)

    async def _period_matches(
        self,
        session: AsyncSession,
        user: User,
        row: Subscription,
        tariff: Tariff,
        target: PeriodAccess,
    ) -> bool:
        now = panel_time(datetime.now(UTC))
        values = self._period_values(tariff, target, now)
        limits = await self._period_limits(session, row, tariff, now)
        values.update(limits)
        if any(getattr(row, field) != value for field, value in values.items()):
            return False
        state = AccessState.model_validate(row)
        if str(user.panel_user_uuid) != state.panel_user_uuid:
            return False
        active = await subscription_dal.get_active_subscriptions_for_user(session, state.user_id)
        if any(
            subscription.panel_user_uuid == state.panel_user_uuid
            and subscription.panel_subscription_uuid != state.panel_subscription_uuid
            for subscription in active
        ):
            return False
        snapshot = await self.service._get_panel_user_for_entitlement_verification(
            state.panel_user_uuid
        )
        if snapshot is None:
            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
        reference = snapshot.get("subscriptionUuid") or snapshot.get("shortUuid")
        if reference != state.panel_subscription_uuid:
            return False
        # Keep exact contract dates even inside the host verifier's one-second tolerance.
        try:
            expiry = datetime.fromisoformat(str(snapshot.get("expireAt")).replace("Z", "+00:00"))
            if panel_time(expiry) != target.ends_at:
                return False
        except ValueError:
            return False
        external = await squad_dal.get_active_external_override(
            session, user_id=state.user_id, panel_user_uuid=state.panel_user_uuid
        )
        if target.external_squad_uuid is None:
            if external is not None:
                return False
        elif (
            external is None
            or external.mode != "set"
            or external.squad_uuid != target.external_squad_uuid
        ):
            return False
        managed = self.service._panel_squads_for_tariff(tariff) or []
        previous_squads = self._managed_squads(row)
        overrides = await squad_dal.get_active_overrides(
            session, user_id=state.user_id, panel_user_uuid=state.panel_user_uuid, kind="internal"
        )
        if any(
            override.source == "panel" and override.squad_uuid in [*previous_squads, *managed]
            for override in overrides
        ):
            return False
        active_squads = (
            self.service._panel_squads_for_tariff(
                tariff, include_premium=not limits["premium_is_limited"]
            )
            or []
        )
        # Detect manual additions without persisting overrides or editing a matching profile.
        manual = detect_panel_manual_internal_squads(
            normalize_panel_internal_squad_uuids(snapshot), [*previous_squads, *managed]
        )
        fields = await self.service.build_effective_panel_squad_fields(
            session,
            user_id=state.user_id,
            panel_user_uuid=state.panel_user_uuid,
            managed_internal_squads=[*active_squads, *manual],
            discover_panel_overrides=False,
        )
        # The contract, including inheritance/clearing, takes precedence over panel discovery.
        fields["externalSquadUuid"] = (
            target.external_squad_uuid or self.service.settings.parsed_user_external_squad_uuid
        )
        payload = self.service._build_panel_update_payload(
            expire_at=target.ends_at,
            status="ACTIVE" if state.is_active else "EXPIRED",
            traffic_limit_bytes=limits["traffic_limit_bytes"],
            traffic_limit_strategy=self.service._period_tariff_traffic_strategy(tariff),
            hwid_device_limit=self.service._effective_hwid_limit(
                self.service._base_hwid_limit_for_tariff(tariff), limits["extra_hwid_devices"]
            ),
            include_default_squads=False,
        )
        payload.update(fields)
        # The service's tag planner can mutate User; use its pure native ownership policy here.
        tariffs = self.service.settings.tariffs_config
        tag = plan_panel_tariff_tag(
            current_tag=snapshot.get("tag"),
            managed_tag=user.managed_panel_tariff_tag,
            desired_tag=panel_tariff_tag_for_key(tariff.key, tariffs),
            known_tariff_tags=configured_tariff_tags(tariffs),
        )
        payload.update(tag.verification_payload)
        payload["uuid"] = state.panel_user_uuid
        return not self.service._panel_entitlement_mismatches(snapshot, payload)

    async def assign_period(
        self, session: AsyncSession, user_id: int, target: PeriodAccess
    ) -> AccessState:
        user = await self._lock_user(session, user_id)
        previous = await self._current(session, user_id)
        await self._require_resolved_renewal(session, previous)
        await self._require_supported_quotas(session, previous)
        tariff = self._period_tariff(target.tariff_key)
        previous_squads = self._managed_squads(previous)
        managed = self.service._panel_squads_for_tariff(tariff) or []
        base_devices = self.service._base_hwid_limit_for_tariff(tariff)
        strategy = self.service._period_tariff_traffic_strategy(tariff)
        link = await self.service._get_or_create_panel_user_link(
            session,
            user_id,
            user,
            create_options=PanelUserCreateOptions(
                default_expire_days=0,
                expire_at=target.ends_at,
                default_traffic_limit_bytes=self.service._traffic_limit_for_period_tariff(tariff),
                default_traffic_limit_strategy=strategy,
                hwid_device_limit=base_devices,
                specific_squad_uuids=tuple(managed),
                external_squad_uuid=(
                    target.external_squad_uuid
                    or self.service.settings.parsed_user_external_squad_uuid
                ),
                tag=tariff.key,
            ),
        )
        if not link.panel_user_uuid or not link.panel_subscription_uuid or not link.panel_user:
            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
        # Preserve real manual exceptions through the host, excluding both sides of
        # this transition so a retry cannot mistake old/new managed squads for manual ones.
        await self.service.capture_panel_squad_overrides(
            session,
            user_id=user_id,
            panel_user_uuid=link.panel_user_uuid,
            managed_internal_squads=[*previous_squads, *managed],
            panel_user_snapshot=link.panel_user,
        )
        now = panel_time(datetime.now(UTC))
        # Upsert uses the stable panel subscription identity, including inactive subscriptions.
        row = await subscription_dal.upsert_subscription(
            session,
            {
                "user_id": user_id,
                "panel_user_uuid": link.panel_user_uuid,
                "panel_subscription_uuid": link.panel_subscription_uuid,
                "start_date": (
                    (AccessState.model_validate(previous).start_date or now)
                    if previous is not None
                    else now
                ),
                **self._period_values(tariff, target, now),
            },
        )
        await record_grant_opt_out(session, row)
        state = AccessState.model_validate(row)
        limits = await self._period_limits(session, row, tariff, now)
        await subscription_dal.update_subscription(session, state.subscription_id, limits)
        await subscription_dal.deactivate_other_active_subscriptions(
            session, state.panel_user_uuid, link.panel_subscription_uuid
        )
        # Native inheritance requires an explicit confirmed reset first. Without
        # a default, simply removing the override omits the panel field and leaves
        # the old external squad in place. Do not infer ownership from `source`:
        # the host can rediscover even our own previous override as source=panel.
        external = (
            target.external_squad_uuid or self.service.settings.parsed_user_external_squad_uuid
        )
        await squad_dal.set_external_override(
            session,
            user_id=user_id,
            panel_user_uuid=state.panel_user_uuid,
            mode="set" if external else "cleared",
            squad_uuid=external,
            source=SOURCE,
        )
        await self._remove_obsolete_panel_overrides(session, state, [*previous_squads, *managed])
        active_squads = (
            self.service._panel_squads_for_tariff(
                tariff, include_premium=not limits["premium_is_limited"]
            )
            or []
        )
        await self._synchronize(
            session,
            user,
            row,
            managed_squads=active_squads,
            strategy=strategy,
            devices=self.service._effective_hwid_limit(base_devices, limits["extra_hwid_devices"]),
            is_trial=False,
        )
        remember_subscription_tariff_managed_squad_uuids(row, managed)
        if target.external_squad_uuid is None:
            await squad_dal.deactivate_external_override(
                session, user_id=user_id, panel_user_uuid=state.panel_user_uuid
            )
        await session.flush()
        return AccessState.model_validate(row)

    def _period_values(
        self, tariff: Tariff, target: PeriodAccess, now: datetime
    ) -> dict[str, object]:
        return {
            "end_date": target.ends_at,
            "is_active": target.ends_at > now,
            "status_from_panel": "ACTIVE" if target.ends_at > now else "EXPIRED",
            "provider": "admin",
            "auto_renew_enabled": False,
            "tariff_key": tariff.key,
            "tariff_binding_source": "admin",
            "tariff_binding_note": SOURCE,
            "gift_terms_snapshot": None,
            "duration_months": 0,
            "duration_days": None,
            "period_semantics": None,
            "tier_baseline_bytes": tariff.monthly_bytes,
            "premium_baseline_bytes": tariff.premium_monthly_bytes,
            "hwid_device_limit": self.service._base_hwid_limit_for_tariff(tariff),
            "hwid_device_limit_is_override": False,
            "is_throttled": False,
            "skip_notifications": False,
            "suppress_early_expiry_notifications": False,
            "effective_monthly_price_rub": self.service._tariff_effective_monthly_price(
                tariff, default_currency_key_for_settings(self.service.settings)
            ),
        }

    async def _period_limits(
        self, session: AsyncSession, row: Subscription, tariff: Tariff, now: datetime
    ) -> dict[str, int | bool]:
        state = AccessState.model_validate(row)
        extra_devices = await tariff_dal.sum_active_hwid_devices(
            session, subscription_id=state.subscription_id, at=now
        )
        limit = self.service._traffic_limit_for_period_tariff(
            tariff,
            topup_balance_bytes=state.topup_balance_bytes,
            regular_bonus_bytes=state.regular_bonus_bytes,
            regular_unlimited_override=state.regular_unlimited_override,
            traffic_used_bytes=state.traffic_used_bytes or 0,
            hwid_device_bonus_bytes=await self.service._hwid_device_traffic_bonus_bytes_for_sub(
                session, row
            ),
        )
        premium_limit = self.service._premium_effective_limit_bytes(
            tariff.premium_monthly_bytes,
            state.premium_topup_balance_bytes,
            state.premium_topup_used_bytes,
            state.premium_bonus_bytes,
        )
        premium_limited = self.service._premium_access_should_be_limited(
            tariff,
            premium_limit_bytes=premium_limit,
            premium_used_bytes=state.premium_used_bytes,
            premium_unlimited_override=state.premium_unlimited_override,
        )
        return {
            "traffic_limit_bytes": limit,
            "extra_hwid_devices": extra_devices,
            "premium_is_limited": premium_limited,
        }

    async def _departure_subscription(
        self, session: AsyncSession, user_id: int
    ) -> tuple[User, Subscription]:
        user = await self._lock_user(session, user_id, allow_pause=True)
        paused = suspended_id(user)
        if paused is None:
            row = await self._current(session, user_id)
            if row is None:
                raise AccessError(AccessFailure.SUBSCRIPTION_MISSING)
        else:
            row = await preserve_pause(session, self.service, user, paused, replacing_source=SOURCE)
        await self._require_resolved_renewal(session, row)
        await self._require_supported_quotas(session, row)
        if paused is not None:
            # The replacement owns the same savepoint. Native resume would
            # first re-enable the old period and compensate the paused days.
            await subscription_dal.update_subscription(
                session, paused, {"suspended_at": None, "suspension_end_date": None}
            )
        return user, row

    async def grant_trial(
        self, session: AsyncSession, user_id: int, target: TrialAccess
    ) -> AccessState:
        self._require_trial()
        user, row = await self._departure_subscription(session, user_id)
        state = AccessState.model_validate(row)
        repeated = (
            state.provider == "trial"
            and state.tariff_key is None
            and state.start_date == target.starts_at
            and state.end_date == target.ends_at
        )
        settings = self.service.settings
        trial_squads = self.service._trial_all_panel_squad_uuids()
        snapshot = await self.service._get_panel_user_for_entitlement_verification(
            state.panel_user_uuid
        )
        if snapshot is None:
            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
        await self.service.capture_panel_squad_overrides(
            session,
            user_id=user_id,
            panel_user_uuid=state.panel_user_uuid,
            managed_internal_squads=[*self._managed_squads(row), *trial_squads],
            panel_user_snapshot=snapshot,
        )
        await self._remove_obsolete_panel_overrides(session, state, self._managed_squads(row))
        # Explicitly clear a corporate external squad when there is no default squad.
        external = settings.parsed_user_external_squad_uuid
        await squad_dal.set_external_override(
            session,
            user_id=user_id,
            panel_user_uuid=state.panel_user_uuid,
            mode="set" if external else "cleared",
            squad_uuid=external,
            source=SOURCE,
        )
        if not repeated:
            # A new standard trial replaces additional device entitlements but keeps
            # their purchase/payment history. Use the host's expiry operation.
            purchases = await tariff_dal.get_hwid_device_value_entries(
                session, subscription_id=state.subscription_id, at=target.starts_at
            )
            await tariff_dal.expire_hwid_device_purchases(
                session,
                purchase_ids=[int(purchase["purchase_id"]) for purchase in purchases],
                at=target.starts_at,
            )
            # Native reset eligibility keeps account, payments and older subscription rows.
            # Clear fields which activate_trial_subscription leaves on the reused current row.
            await subscription_dal.update_subscription(
                session,
                state.subscription_id,
                {
                    "is_active": False,
                    "start_date": target.starts_at,
                    "tariff_key": None,
                    "gift_terms_snapshot": None,
                    "tier_baseline_bytes": settings.trial_traffic_limit_bytes,
                    "topup_balance_bytes": 0,
                    "regular_bonus_bytes": 0,
                    "regular_unlimited_override": False,
                    "premium_bonus_bytes": 0,
                    "premium_unlimited_override": False,
                    # Host generic limit sync otherwise falls back to USER_HWID_DEVICE_LIMIT.
                    "hwid_device_limit_is_override": True,
                    "extra_hwid_devices": 0,
                    "period_start_at": None,
                    "premium_period_start_at": None,
                    "traffic_period_lifetime_start_bytes": None,
                    "traffic_topup_accounting_state": None,
                    "effective_monthly_price_rub": None,
                    "is_throttled": False,
                },
            )
            await user_dal.mark_trial_eligibility_reset(session, user_id, reset_at=target.starts_at)
            # Apply squad changes first: native trial activation discovers panel overrides.
            # Otherwise it would adopt the old corporate squads as manual exceptions.
            fields = await self.service.build_effective_panel_squad_fields(
                session,
                user_id=user_id,
                panel_user_uuid=state.panel_user_uuid,
                managed_internal_squads=trial_squads,
                discover_panel_overrides=False,
            )
            await self._push(state.panel_user_uuid, fields)
            # Native activation may consume a deferred welcome bonus. That is
            # accepted: departure still restores only the fixed standard trial.
            await self._consume_trial_welcome_traffic(session, user, user_id)
            # Core 3.8.3's payment flag only skips captcha for this call. Reuse it
            # for the authorized corporate departure, without creating a payment,
            # changing shared settings or granting the account a captcha proof.
            # Older Core versions have no captcha gate and no such parameter.
            trial_options: dict[str, bool] = {}
            if (
                "captcha_verified_payment"
                in signature(self.service.activate_trial_subscription).parameters
            ):
                trial_options["captcha_verified_payment"] = True
            result = await self.service.activate_trial_subscription(
                session, user_id, commit=False, emit_event=False, **trial_options
            )
            if not result or result.get("activated") is not True:
                raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
            # The native activation may roll back on failure; never continue after that.
            activated = await self._current(session, user_id)
            if activated is None:
                raise AccessError(AccessFailure.SUBSCRIPTION_MISSING)
            row = activated
            state = AccessState.model_validate(row)
        await record_grant_opt_out(session, row)
        active = target.ends_at > datetime.now(UTC)
        trial_values: dict[str, object] = {
            "start_date": target.starts_at,
            "end_date": target.ends_at,
            "is_active": active,
            "status_from_panel": "TRIAL" if active else "EXPIRED",
        }
        devices = state.hwid_device_limit
        if target.limits is not None:
            # Activation reads current login settings. The operation retains the terms
            # accepted before the first attempt, alongside any native carried traffic.
            baseline = target.limits.regular_bytes
            trial_values.update(
                tier_baseline_bytes=baseline,
                traffic_limit_bytes=baseline + state.regular_bonus_bytes if baseline else 0,
                premium_baseline_bytes=target.limits.premium_bytes,
            )
            if target.limits.devices is not None:
                # None means the host leaves device policy inherited. Zero is explicit.
                devices = target.limits.devices
                trial_values.update(hwid_device_limit=devices, hwid_device_limit_is_override=True)
        await subscription_dal.update_subscription(session, state.subscription_id, trial_values)
        await self._synchronize(
            session,
            user,
            row,
            managed_squads=trial_squads,
            strategy=settings.TRIAL_TRAFFIC_STRATEGY,
            devices=devices,
            is_trial=True,
        )
        remember_subscription_tariff_managed_squad_uuids(row, trial_squads)
        # After verified removal, standard default inheritance can resume.
        await squad_dal.deactivate_external_override(
            session, user_id=user_id, panel_user_uuid=state.panel_user_uuid
        )
        await session.flush()
        return AccessState.model_validate(row)

    async def _consume_trial_welcome_traffic(
        self, session: AsyncSession, user: User, user_id: int
    ) -> None:
        if find_spec("bot.services.referral_traffic") is None:
            return
        settings = self.service.settings
        welcome = cast(_TrialWelcome, import_module("bot.services.referral_welcome_trial"))
        if welcome.welcome_premium_gb(settings) and await welcome.eligible_trial_welcome(
            session, settings, user
        ):
            # 3.9 queues an actual reward even with emit_event=False. Consume the
            # eligible deferred reward with the trial, under the same rollback.
            await user_dal.update_user(
                session, user_id, {"referral_welcome_bonus_claimed_at": datetime.now(UTC)}
            )

    async def disable_access(
        self, session: AsyncSession, user_id: int, target: DisabledAccess
    ) -> AccessState:
        """Q-02: remove corporate entitlements without creating a trial or a payment."""
        user, row = await self._departure_subscription(session, user_id)
        state = AccessState.model_validate(row)
        previous = self._managed_squads(row)
        defaults = list(self.service.settings.parsed_user_squad_uuids or [])
        snapshot = await self.service._get_panel_user_for_entitlement_verification(
            state.panel_user_uuid
        )
        if snapshot is None:
            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
        await self.service.capture_panel_squad_overrides(
            session,
            user_id=user_id,
            panel_user_uuid=state.panel_user_uuid,
            managed_internal_squads=[*previous, *defaults],
            panel_user_snapshot=snapshot,
        )
        await self._remove_obsolete_panel_overrides(session, state, previous)
        external = self.service.settings.parsed_user_external_squad_uuid
        await squad_dal.set_external_override(
            session,
            user_id=user_id,
            panel_user_uuid=state.panel_user_uuid,
            mode="set" if external else "cleared",
            squad_uuid=external,
            source=SOURCE,
        )
        await subscription_dal.update_subscription(
            session,
            state.subscription_id,
            {
                "end_date": min(target.ends_at, panel_time(datetime.now(UTC))),
                "is_active": False,
                "status_from_panel": "EXPIRED",
                "tariff_key": None,
                "provider": "admin",
                "tariff_binding_source": "admin",
                "tariff_binding_note": SOURCE,
                "gift_terms_snapshot": None,
                "tier_baseline_bytes": None,
                "premium_baseline_bytes": 0,
                "hwid_device_limit_is_override": False,
                "effective_monthly_price_rub": None,
                "is_throttled": False,
            },
        )
        await subscription_dal.deactivate_all_user_subscriptions(session, user_id)
        await session.refresh(row)
        await self._synchronize(
            session,
            user,
            row,
            managed_squads=defaults,
            strategy=self.service.settings.USER_TRAFFIC_STRATEGY,
            devices=self.service.settings.USER_HWID_DEVICE_LIMIT,
            is_trial=False,
        )
        remember_subscription_tariff_managed_squad_uuids(row, defaults)
        await squad_dal.deactivate_external_override(
            session, user_id=user_id, panel_user_uuid=state.panel_user_uuid
        )
        await session.flush()
        return AccessState.model_validate(row)

    async def _synchronize(
        self,
        session: AsyncSession,
        user: User,
        row: Subscription,
        *,
        managed_squads: list[str],
        strategy: str,
        devices: int | None,
        is_trial: bool,
    ) -> None:
        state = AccessState.model_validate(row)
        snapshot = await self.service._get_panel_user_for_entitlement_verification(
            state.panel_user_uuid
        )
        if snapshot is None:
            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
        tag = self.service._plan_panel_tariff_tag(
            user, snapshot, state.tariff_key, source=SOURCE, is_trial=is_trial
        )
        payload = self.service._build_panel_update_payload(
            expire_at=state.end_date,
            status="ACTIVE" if state.is_active else "EXPIRED",
            traffic_limit_bytes=state.traffic_limit_bytes,
            traffic_limit_strategy=strategy,
            hwid_device_limit=devices,
            include_default_squads=False,
        )
        payload.update(
            await self.service.build_effective_panel_squad_fields(
                session,
                user_id=state.user_id,
                panel_user_uuid=state.panel_user_uuid,
                managed_internal_squads=managed_squads,
                discover_panel_overrides=False,
            )
        )
        payload.update(self.service._panel_identity_payload_for_user(user))
        payload.update(tag.verification_payload)
        confirmed = await self._push(state.panel_user_uuid, payload)
        self.service._remember_confirmed_panel_tariff_tag(user, tag, confirmed)

    async def _push(self, panel_user_uuid: str, fields: dict[str, object]) -> dict[str, object]:
        result = await self.service.panel_service.update_user_details_on_panel(
            panel_user_uuid, fields
        )
        confirmed = await self.service._confirmed_panel_entitlement(
            panel_user_uuid, result, fields, source=SOURCE
        )
        if confirmed is None:
            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
        return dict(confirmed)

    async def _current(self, session: AsyncSession, user_id: int) -> Subscription | None:
        user = await get_user_by_id(session, user_id)
        if user is None:
            raise AccessError(AccessFailure.USER_MISSING)
        if user.panel_user_uuid:
            snapshot = await self.service.panel_service.get_user_by_uuid(str(user.panel_user_uuid))
            if snapshot:
                reference = snapshot.get("subscriptionUuid") or snapshot.get("shortUuid")
                if isinstance(reference, str):
                    row = await subscription_dal.get_subscription_by_panel_subscription_uuid(
                        session, reference
                    )
                    if row is not None:
                        await session.refresh(row)
                        if AccessState.model_validate(row).user_id != user_id:
                            raise AccessError(AccessFailure.PANEL_UNCONFIRMED)
                        return row
        # This includes expired rows; get_active_subscription_by_user_id would lose them.
        row = await subscription_dal.get_latest_subscription_by_user_id(
            session,
            user_id,
            panel_user_uuid=str(user.panel_user_uuid) if user.panel_user_uuid else None,
        )
        if row is not None:
            await session.refresh(row)
        return row

    async def _lock_user(
        self, session: AsyncSession, user_id: int, *, allow_pause: bool = False
    ) -> User:
        options: dict[str, bool] = {}
        if hasattr(User, "suspended_subscription_id"):
            options["with_suspension"] = True
        user = await user_dal.lock_user_by_id(session, user_id, **options)
        if user is None:
            raise AccessError(AccessFailure.USER_MISSING)
        if not allow_pause and suspended_id(user) is not None:
            raise AccessError(AccessFailure.SUBSCRIPTION_SUSPENDED)
        return user

    def _period_tariff(self, key: str) -> Tariff:
        try:
            tariff = self.service._resolve_tariff(key, "period")
        except (KeyError, ValueError) as exc:
            raise AccessError(AccessFailure.TARIFF_UNAVAILABLE) from exc
        if tariff is None:
            raise AccessError(AccessFailure.TARIFF_UNAVAILABLE)
        return tariff

    def _require_trial(self) -> None:
        if not self.trial_enabled:
            raise AccessError(AccessFailure.TRIAL_UNAVAILABLE)

    @staticmethod
    async def _require_resolved_renewal(session: AsyncSession, row: Subscription | None) -> None:
        if row is None:
            return
        # The host wallet scheduler locks the subscription without locking the account.
        await session.refresh(row, with_for_update=True)
        if row.auto_renew_enabled:
            # Q-03: require native cancellation, never cancel an external recurrence here.
            raise AccessError(AccessFailure.RENEWAL_POLICY_REQUIRED)

    async def _require_supported_quotas(
        self, session: AsyncSession, row: Subscription | None
    ) -> None:
        if row is None:
            return
        # Flexible quota windows override the tariff in the native worker. This host
        # revision has no DAL/service operation to retire them while retaining history.
        # Do not announce a tariff/trial change that its worker would undo.
        windows = await tariff_dal.list_flexible_traffic_limit_records_in_window(
            session,
            subscription_id=AccessState.model_validate(row).subscription_id,
            valid_from=datetime.now(UTC),
            valid_until=datetime.max.replace(tzinfo=UTC),
        )
        if windows:
            raise AccessError(AccessFailure.FLEXIBLE_LIMITS_UNSUPPORTED)

    def _managed_squads(self, row: Subscription | None) -> list[str]:
        managed, _ = self.service._managed_panel_squad_uuids_for_subscription(row)
        return list(dict.fromkeys([*managed, *subscription_tariff_managed_squad_uuids(row)]))

    async def _remove_obsolete_panel_overrides(
        self, session: AsyncSession, state: AccessState, squads: list[str]
    ) -> None:
        await squad_dal.deactivate_panel_internal_overrides_for_squads(
            session,
            user_id=state.user_id,
            panel_user_uuid=state.panel_user_uuid,
            squad_uuids=squads,
        )
