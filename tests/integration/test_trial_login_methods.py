"""Minishop 3.9 trial terms through membership departure and worker retries."""

from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from uuid import uuid4

import pytest
from db.dal import subscription_dal, user_dal
from db.models import Subscription
from minishop_corp.integration.access import AccessAdapter
from minishop_corp.integration.contracts import ContractHost
from minishop_corp.membership_types import DepartMembership
from minishop_corp.memberships import Memberships
from minishop_corp.storage.schema import Operation
from sqlalchemy import func, select

from .conftest import TRIAL_SQUAD, USER_ID, Host
from .test_memberships import execute, invitation, joined

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        find_spec("bot.services.trial_terms") is None,
        reason="Minishop 3.9 trial terms required",
    ),
]

PREMIUM_SQUAD = "10000000-0000-4000-8000-000000000004"
GIB = 1024**3


@pytest.mark.parametrize("scope", ["self", "manager"])
async def test_departure_preserves_native_login_terms_across_retry(host: Host, scope: str) -> None:
    manager = USER_ID + 1
    await user_dal.create_user(host.session, {"user_id": manager, "first_name": "Manager"})
    await user_dal.update_user(
        host.session, USER_ID, {"email": "member@example.com", "telegram_id": 892001}
    )
    memberships = Memberships(ContractHost(host.service))
    draft = await invitation(host.session, manager=manager)
    confirmation = await memberships.confirm(host.session, USER_ID, draft)
    assert confirmation.operation is not None
    assert await execute(host, confirmation.operation.id)

    settings = host.settings
    settings.TRIAL_PREMIUM_SQUAD_UUIDS = PREMIUM_SQUAD
    settings.TRIAL_TELEGRAM_DURATION_DAYS = 7
    settings.TRIAL_EMAIL_DURATION_DAYS = 5
    settings.TRIAL_TELEGRAM_TRAFFIC_LIMIT_GB = 4
    settings.TRIAL_EMAIL_TRAFFIC_LIMIT_GB = 6
    settings.TRIAL_TELEGRAM_PREMIUM_TRAFFIC_LIMIT_GB = 6
    settings.TRIAL_EMAIL_PREMIUM_TRAFFIC_LIMIT_GB = 2
    settings.TRIAL_TELEGRAM_HWID_DEVICE_LIMIT = 0 if scope == "manager" else 3
    settings.TRIAL_EMAIL_HWID_DEVICE_LIMIT = 7
    devices = 0 if scope == "manager" else 7

    request = DepartMembership(request_id=uuid4())
    # A delayed operation has a distinct deadline beyond the panel verifier's tolerance.
    started = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
    actor = USER_ID if scope == "self" else manager
    departure_scope = "self" if scope == "self" else "manager"
    departure = await memberships.depart(
        host.session,
        actor,
        confirmation.operation.membership_id,
        request,
        scope=departure_scope,
        contract_id=draft.offer.contract_id,
        now=started,
    )
    operation = await host.session.get(Operation, departure.id)
    assert operation is not None
    target = dict(operation.target)

    host.panel.fail_after_trial_activation = True
    assert not await execute(host, departure.id)
    assert host.panel.trial_applied
    await host.session.refresh(operation)
    assert operation.state == "retry" and operation.target == target

    host.panel.fail_after_trial_activation = False
    await user_dal.update_user(host.session, USER_ID, {"telegram_id": None})
    settings.TRIAL_EMAIL_DURATION_DAYS = 12
    settings.TRIAL_EMAIL_TRAFFIC_LIMIT_GB = 20
    settings.TRIAL_EMAIL_PREMIUM_TRAFFIC_LIMIT_GB = 30
    settings.TRIAL_EMAIL_HWID_DEVICE_LIMIT = 19
    assert await execute(host, departure.id, due=True)

    state = await AccessAdapter(host.service).read(host.session, USER_ID)
    assert state is not None and state.provider == "trial"
    assert state.start_date == started and state.end_date == started + timedelta(days=7)
    row = await subscription_dal.get_active_subscription_by_user_id(host.session, USER_ID)
    assert row is not None
    assert row.traffic_limit_bytes == row.tier_baseline_bytes == 6 * GIB
    assert row.premium_baseline_bytes == 6 * GIB
    assert row.hwid_device_limit == devices
    panel = host.panel.users[state.panel_user_uuid]
    assert panel["trafficLimitBytes"] == 6 * GIB
    assert panel["hwidDeviceLimit"] == devices
    assert set(panel["activeInternalSquads"]) == {TRIAL_SQUAD, PREMIUM_SQUAD}
    assert panel["expireAt"] == state.end_date.isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )
    assert await host.service.sync_hwid_device_limit_to_panel(host.session, USER_ID) == devices
    subscriptions = (
        select(func.count()).select_from(Subscription).where(Subscription.user_id == USER_ID)
    )
    assert await host.session.scalar(subscriptions) == 1

    calls = len(host.panel.requests)
    repeated = await memberships.depart(
        host.session,
        actor,
        confirmation.operation.membership_id,
        request,
        scope=departure_scope,
        contract_id=draft.offer.contract_id,
    )
    assert repeated.id == departure.id and repeated.state == "succeeded"
    assert len(host.panel.requests) == calls


async def test_corporate_departure_consumes_welcome_without_granting_traffic(host: Host) -> None:
    from db.dal import reward_dal

    settings = host.settings
    settings.REFERRAL_PROGRAM_ENABLED = True
    settings.REFERRAL_WELCOME_BONUS_ADDS_TO_TRIAL = True
    settings.REFERRAL_WELCOME_BONUS_WITHOUT_TELEGRAM_ENABLED = True
    settings.REFERRAL_WELCOME_PREMIUM_GB = 5
    settings.TRIAL_PAYMENT_ENABLED = False
    settings.TRIAL_PREMIUM_SQUAD_UUIDS = PREMIUM_SQUAD
    referrer, ordinary = USER_ID + 1, USER_ID + 2
    await user_dal.create_user(host.session, {"user_id": referrer})
    await user_dal.create_user(host.session, {"user_id": ordinary, "referred_by_id": referrer})
    user = await user_dal.update_user(host.session, USER_ID, {"referred_by_id": referrer})
    assert user is not None

    _, member = await joined(host)
    departure = await Memberships(ContractHost(host.service)).depart(
        host.session, USER_ID, member, DepartMembership(request_id=uuid4())
    )
    host.panel.fail_trial_activation = True
    assert not await execute(host, departure.id)
    await host.session.refresh(user)
    assert user.referral_welcome_bonus_claimed_at is None
    host.panel.fail_trial_activation = False
    assert await execute(host, departure.id, due=True)
    await host.session.refresh(user)
    assert user.referral_welcome_bonus_claimed_at is not None
    assert (
        await reward_dal.grant_for_event(host.session, USER_ID, "referral_welcome", "registration")
        is None
    )

    trial = await host.service.activate_trial_subscription(
        host.session, ordinary, commit=False, emit_event=False
    )
    assert trial is not None and trial["activated"]
    reward = await reward_dal.grant_for_event(
        host.session, ordinary, "referral_welcome", "registration"
    )
    assert reward is not None and reward.premium_bytes == 5 * GIB
