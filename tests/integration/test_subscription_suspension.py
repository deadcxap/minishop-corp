"""Use the native admin pause/resume API and the real corporate operation worker."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from typing import Literal
from uuid import uuid4

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from bot.app.web.admin_api_impl.auth import admin_auth_middleware
from bot.app.web.context import SESSION_FACTORY, SETTINGS, SUBSCRIPTION_SERVICE
from bot.app.web.webapp.assets import _csrf_protection_middleware
from bot.infra import events
from bot.plugins.spec import WEB_SCOPE_WEBAPP, PluginContext
from bot.services.account_roles import grant_role
from db.dal import subscription_dal, user_dal
from db.models import Payment, Subscription
from minishop_corp import plugin
from minishop_corp.integration.access_types import panel_time
from minishop_corp.integration.contracts import ContractHost
from minishop_corp.membership_types import DepartMembership
from minishop_corp.memberships import Memberships
from minishop_corp.storage.reconciliation import candidates, schedule_member
from minishop_corp.storage.schema import Contract, Invitation, Membership, Operation
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from .conftest import CORP_SQUAD, TRIAL_SQUAD, USER_ID, Host
from .test_access import seed_personal
from .test_contracts import ADMIN_PATH, MANAGER, OTHER, USER_PATH, authorization
from .test_memberships import execute, invitation, joined
from .test_reconciliation import due, revise

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        find_spec("bot.app.web.admin_api_impl.users_suspension") is None,
        reason="Minishop has no native subscription suspension API",
    ),
]

ADMIN = OTHER
SUSPENSION_PATH = "/api/admin/users/{user_id}/subscription-suspension"


@pytest_asyncio.fixture(loop_scope="session")
async def client(host: Host) -> AsyncIterator[TestClient]:
    from bot.app.web.admin_api_impl.users_suspension import (
        admin_user_subscription_suspension_route,
    )

    for identifier in (ADMIN, MANAGER):
        await user_dal.create_user(host.session, {"user_id": identifier})
    await grant_role(host.session, ADMIN, "admin", source="corp_test")
    app = web.Application(middlewares=[_csrf_protection_middleware, admin_auth_middleware])
    app[SETTINGS] = host.settings
    app[SESSION_FACTORY] = async_sessionmaker(
        bind=host.session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    app[SUBSCRIPTION_SERVICE] = host.service
    app.router.add_post(SUSPENSION_PATH, admin_user_subscription_suspension_route)
    plugin.setup_web(PluginContext(host.settings), app, scope=WEB_SCOPE_WEBAPP)
    async with TestClient(TestServer(app)) as result:
        yield result


async def set_pause(client: TestClient, host: Host, suspended: bool) -> Subscription:
    row = await subscription_dal.get_latest_subscription_by_user_id(host.session, USER_ID)
    assert row is not None
    await host.session.commit()
    response = await client.post(
        SUSPENSION_PATH.format(user_id=USER_ID),
        headers=authorization(host, ADMIN),
        json={"subscription_id": row.subscription_id, "suspended": suspended},
    )
    assert response.status == 200, await response.text()
    await host.session.refresh(row)
    assert (row.suspended_at is not None) is suspended
    assert (row.suspension_end_date is not None) is suspended
    assert row.is_active is not suspended
    expected = "DISABLED" if suspended else "ACTIVE"
    assert row.status_from_panel == host.panel.users[row.panel_user_uuid]["status"] == expected
    return row


@pytest.mark.parametrize("enrollment", ["invitation", "admin"])
async def test_paused_personal_subscription_blocks_enrollment(
    client: TestClient, host: Host, enrollment: str
) -> None:
    await seed_personal(host, "paid")
    row = await set_pause(client, host, True)
    draft = await invitation(host.session)
    await host.session.commit()
    calls = len(host.panel.user_updates)
    if enrollment == "invitation":
        path = USER_PATH + "/membership/confirm"
        payload = draft.model_dump(mode="json")
        payload["code"] = draft.code.get_secret_value()
        actor = USER_ID
    else:
        path = f"{ADMIN_PATH}/{draft.offer.contract_id}/members"
        payload = {"request_id": str(uuid4()), "user_id": USER_ID, "expected_version": 1}
        actor = ADMIN
    response = await client.post(path, headers=authorization(host, actor), json=payload)
    assert response.status == 409, await response.text()
    assert (await response.json())["error"] == "minishop_corp_subscription_suspended"
    invite = await host.session.get(Invitation, draft.offer.invitation_id, populate_existing=True)
    assert invite is not None and invite.used_count == invite.reserved_count == 0
    assert (
        await host.session.scalar(
            select(func.count()).select_from(Membership).where(Membership.user_id == USER_ID)
        )
        == 0
    )
    await host.session.refresh(row)
    assert row.suspended_at is not None and not row.is_active and row.tariff_key == "personal"
    assert len(host.panel.user_updates) == calls


async def test_pause_between_reservation_and_delivery_retries_after_resume(
    client: TestClient, host: Host
) -> None:
    await seed_personal(host, "paid")
    draft = await invitation(host.session)
    service = Memberships(ContractHost(host.service))
    result = await service.confirm(host.session, USER_ID, draft)
    assert result.operation is not None
    row = await set_pause(client, host, True)
    calls = len(host.panel.user_updates)
    assert not await execute(host, result.operation.id)
    operation = await host.session.get(Operation, result.operation.id)
    assert operation is not None and operation.state == "retry"
    assert operation.error_code == "minishop_corp_subscription_suspended"
    invite = await host.session.get(Invitation, draft.offer.invitation_id)
    assert invite is not None and (invite.reserved_count, invite.used_count) == (1, 0)
    await host.session.refresh(row)
    assert row.tariff_key == "personal" and not row.is_active and row.suspended_at is not None
    assert len(host.panel.user_updates) == calls
    await set_pause(client, host, False)
    assert await execute(host, result.operation.id, due=True)
    await host.session.refresh(invite)
    await host.session.refresh(row)
    assert (invite.reserved_count, invite.used_count) == (0, 1)
    assert row.tariff_key == "corp" and row.is_active
    current = await service.current(host.session, USER_ID)
    assert current is not None and current.state == "active"


async def test_sweep_and_revision_respect_pause_until_native_resume(
    client: TestClient, host: Host
) -> None:
    draft, member_id = await joined(host)
    row = await set_pause(client, host, True)
    paused_at, original_end = row.suspended_at, row.suspension_end_date
    calls = len(host.panel.user_updates)
    assert await execute(host, await due(host, member_id))
    await grant_role(host.session, USER_ID, "admin", source="corp_test")
    revised_end = panel_time(datetime.now(UTC) + timedelta(days=5))
    await revise(host, draft.offer.contract_id, ends_at=revised_end)
    operation_id = await schedule_member(host.session, member_id, now=datetime.now(UTC))
    assert operation_id is not None and await execute(host, operation_id)
    await host.session.refresh(row)
    assert not row.is_active and (row.suspended_at, row.suspension_end_date) == (
        paused_at,
        original_end,
    )
    assert host.panel.users[row.panel_user_uuid]["status"] == "DISABLED"
    assert all(item["status"] != "ACTIVE" for item in host.panel.user_updates[calls:])
    member = await host.session.get(Membership, member_id, populate_existing=True)
    assert member is not None and member.state == "active"
    await set_pause(client, host, False)
    assert await execute(host, await due(host, member_id))
    await host.session.refresh(row)
    assert row.is_active and row.end_date == revised_end
    panel = host.panel.users[row.panel_user_uuid]
    assert (
        panel["status"] == "ACTIVE"
        and datetime.fromisoformat(str(panel["expireAt"])) == revised_end
    )


async def test_sweep_repairs_legacy_reactivation_without_losing_pause(
    client: TestClient, host: Host
) -> None:
    _, member_id = await joined(host)
    row = await set_pause(client, host, True)
    paused_at, original_end = row.suspended_at, row.suspension_end_date
    # Corp 1.1.4 could reactivate both sides without clearing the pause markers.
    await subscription_dal.update_subscription(
        host.session, row.subscription_id, {"is_active": True, "status_from_panel": "ACTIVE"}
    )
    host.panel.users[row.panel_user_uuid]["status"] = "ACTIVE"
    assert await execute(host, await due(host, member_id))
    await host.session.refresh(row)
    assert not row.is_active and row.status_from_panel == "DISABLED"
    assert (row.suspended_at, row.suspension_end_date) == (paused_at, original_end)
    assert host.panel.users[row.panel_user_uuid]["status"] == "DISABLED"
    await set_pause(client, host, False)


@pytest.mark.parametrize("scope", ["self", "manager", "admin"])
@pytest.mark.parametrize("trial", [True, False])
async def test_departure_replaces_paused_period_without_resuming_corporate_access(
    client: TestClient, host: Host, scope: Literal["self", "manager", "admin"], trial: bool
) -> None:
    service = Memberships(ContractHost(host.service))
    draft = await invitation(host.session, manager=MANAGER)
    result = await service.confirm(host.session, USER_ID, draft)
    assert result.operation is not None and await execute(host, result.operation.id)
    row = await set_pause(client, host, True)
    calls = len(host.panel.user_updates)
    host.settings.TRIAL_ENABLED = trial
    actor = {"self": USER_ID, "manager": MANAGER, "admin": ADMIN}[scope]
    contract_id = draft.offer.contract_id if scope != "self" else None
    member_id = result.operation.membership_id
    request = DepartMembership(request_id=uuid4())
    departure = await service.depart(
        host.session, actor, member_id, request, scope=scope, contract_id=contract_id
    )
    assert await execute(host, departure.id)
    await host.session.refresh(row)
    assert row.suspended_at is None and row.suspension_end_date is None
    member = await host.session.get(Membership, member_id, populate_existing=True)
    assert member is not None and member.current_user_id is None
    assert member.state == ("left" if scope == "self" else "excluded")
    panel = host.panel.users[row.panel_user_uuid]
    assert panel["externalSquadUuid"] is None and CORP_SQUAD not in panel["activeInternalSquads"]
    for snapshot in host.panel.user_updates[calls:]:
        if snapshot.get("status") == "ACTIVE":
            assert trial and snapshot["tag"] == "TRIAL"
            assert snapshot["activeInternalSquads"] == [TRIAL_SQUAD]
    if trial:
        operation = await host.session.get(Operation, departure.id)
        assert operation is not None
        assert row.provider == "trial" and row.is_active and row.tariff_key is None
        assert row.start_date == datetime.fromisoformat(str(operation.target["starts_at"]))
        assert row.end_date == datetime.fromisoformat(str(operation.target["ends_at"]))
        assert row.end_date - row.start_date == timedelta(days=3)
        assert panel["status"] == "ACTIVE" and panel["tag"] == "TRIAL"
        assert panel["trafficLimitBytes"] == 1024**3 and panel["hwidDeviceLimit"] == 1
    else:
        assert not row.is_active and row.provider != "trial" and row.end_date <= datetime.now(UTC)
        assert panel["status"] == "EXPIRED"
    calls = len(host.panel.user_updates)
    replay = await service.depart(
        host.session, actor, member_id, request, scope=scope, contract_id=contract_id
    )
    assert replay.id == departure.id and replay.state == "succeeded"
    assert len(host.panel.user_updates) == calls
    assert (
        await host.session.scalar(
            select(func.count()).select_from(Subscription).where(Subscription.user_id == USER_ID)
        )
        == 1
    )
    assert (
        await host.session.scalar(
            select(func.count()).select_from(Payment).where(Payment.user_id == USER_ID)
        )
        == 0
    )


async def test_failed_trial_after_pause_retries_the_original_window(
    client: TestClient, host: Host
) -> None:
    _, member_id = await joined(host)
    row = await set_pause(client, host, True)
    pause = (row.suspended_at, row.suspension_end_date)
    departure = await Memberships(ContractHost(host.service)).depart(
        host.session, USER_ID, member_id, DepartMembership(request_id=uuid4())
    )
    operation = await host.session.get(Operation, departure.id)
    assert operation is not None
    target = dict(operation.target)
    host.panel.fail_trial_activation = True
    assert not await execute(host, departure.id)
    await host.session.refresh(row)
    await host.session.refresh(operation)
    assert operation.state == "retry" and operation.target == target
    assert not row.is_active and (row.suspended_at, row.suspension_end_date) == pause
    assert host.panel.users[row.panel_user_uuid]["status"] == "DISABLED"
    host.panel.fail_trial_activation = False
    assert await execute(host, departure.id, due=True)
    await host.session.refresh(row)
    assert row.suspended_at is None and row.suspension_end_date is None
    assert row.is_active and row.provider == "trial"
    assert row.start_date == datetime.fromisoformat(str(target["starts_at"]))
    assert row.end_date == datetime.fromisoformat(str(target["ends_at"]))
    assert host.panel.users[row.panel_user_uuid]["status"] == "ACTIVE"


async def test_departure_does_not_clear_a_paused_personal_replacement(
    client: TestClient, host: Host
) -> None:
    _, member_id = await joined(host)
    # A personal tariff can replace the corporate one on the same panel identity.
    await seed_personal(host, "paid")
    row = await set_pause(client, host, True)
    assert row.tariff_key == "personal" and row.provider == "yookassa"
    pause = (row.suspended_at, row.suspension_end_date)
    calls = len(host.panel.user_updates)
    departure = await Memberships(ContractHost(host.service)).depart(
        host.session, USER_ID, member_id, DepartMembership(request_id=uuid4())
    )
    assert not await execute(host, departure.id)
    operation = await host.session.get(Operation, departure.id)
    assert operation is not None and operation.state == "retry"
    assert operation.error_code == "minishop_corp_subscription_suspended"
    await host.session.refresh(row)
    assert (row.suspended_at, row.suspension_end_date) == pause
    assert not row.is_active and row.tariff_key == "personal" and row.provider == "yookassa"
    assert host.panel.users[row.panel_user_uuid]["status"] == "DISABLED"
    assert len(host.panel.user_updates) == calls


@pytest.mark.skipif(not hasattr(events, "SUBSCRIPTION_RESUMED"), reason="Core has no resume event")
@pytest.mark.parametrize("expired", [False, True])
async def test_native_resume_wakes_only_current_members_without_waiting_for_sweep(
    client: TestClient, host: Host, monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    monkeypatch.setitem(events._subscribers, events.SUBSCRIPTION_RESUMED, [])
    plugin.setup(PluginContext(host.settings, session_factory=client.app[SESSION_FACTORY]))
    draft, member_id = await joined(host)
    row = await set_pause(client, host, True)
    contract = await host.session.get(Contract, draft.offer.contract_id)
    assert contract is not None
    if expired:
        await grant_role(host.session, USER_ID, "admin", source="corp_test")
        await revise(host, contract.id, ends_at=panel_time(datetime.now(UTC) - timedelta(days=1)))
        await host.session.refresh(contract)
        changed = await schedule_member(host.session, member_id, now=datetime.now(UTC))
        assert changed is not None and await execute(host, changed)
        member = await host.session.get(Membership, member_id, populate_existing=True)
        assert member is not None and member.applied_version != contract.version
    assert await candidates(host.session) == []
    await set_pause(client, host, False)
    assert await candidates(host.session) == [member_id]
    operation = await schedule_member(host.session, member_id, now=datetime.now(UTC))
    assert operation is not None and await execute(host, operation)
    await host.session.refresh(row)
    assert row.end_date == panel_time(contract.ends_at) and row.is_active is not expired
    panel = host.panel.users[row.panel_user_uuid]
    assert panel["status"] == ("EXPIRED" if expired else "ACTIVE")
    assert datetime.fromisoformat(str(panel["expireAt"])) == panel_time(contract.ends_at)
    assert await candidates(host.session) == []

    departure = await Memberships(ContractHost(host.service)).depart(
        host.session, USER_ID, member_id, DepartMembership(request_id=uuid4())
    )
    assert await execute(host, departure.id)
    await set_pause(client, host, True)
    await set_pause(client, host, False)
    former = await host.session.get(Membership, member_id, populate_existing=True)
    assert former is not None and former.scheduled_version == contract.version
    assert await candidates(host.session) == []


async def test_unconfirmed_disable_retries_without_losing_pause(
    client: TestClient, host: Host
) -> None:
    _, member_id = await joined(host)
    row = await set_pause(client, host, True)
    pause = (row.suspended_at, row.suspension_end_date)
    panel = host.panel.users[row.panel_user_uuid]
    panel["status"] = "ACTIVE"
    host.panel.fail_updates = True
    operation_id = await due(host, member_id)
    assert not await execute(host, operation_id)
    operation = await host.session.get(Operation, operation_id)
    assert operation is not None and operation.state == "retry"
    assert operation.error_code == "minishop_corp_panel_unconfirmed"
    await host.session.refresh(row)
    assert (row.suspended_at, row.suspension_end_date) == pause
    host.panel.fail_updates = False
    assert await execute(host, operation_id, due=True)
    await host.session.refresh(row)
    assert (row.suspended_at, row.suspension_end_date) == pause
    assert not row.is_active and panel["status"] == "DISABLED"
