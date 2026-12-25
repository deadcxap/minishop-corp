"""Provider-managed Platega renewals can outlive the local payment method."""

from uuid import uuid4

import pytest
from bot.services.account_roles import grant_role
from db.dal import platega_dal, user_dal
from db.models import PlategaSubscription
from minishop_corp.contracts_types import ContractError
from minishop_corp.integration.access import AccessAdapter
from minishop_corp.integration.billing import live_platega_user_ids
from minishop_corp.integration.contracts import ContractHost
from minishop_corp.membership_types import AddMembership
from minishop_corp.memberships import Memberships
from minishop_corp.storage.schema import Invitation, Operation

from .conftest import USER_ID, Host
from .test_access import seed_personal
from .test_memberships import execute, invitation, joined

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def mandate(host: Host, status: str, user_id: int = USER_ID) -> PlategaSubscription:
    return await platega_dal.upsert_subscription(
        host.session,
        platega_subscription_id=str(uuid4()),
        user_id=user_id,
        amount=100,
        currency="RUB",
        interval_code=3,
        months=1,
        status=status,
    )


@pytest.mark.parametrize("status", ["active", "past_due"])
@pytest.mark.parametrize("enrollment", ["invitation", "admin"])
async def test_live_platega_blocks_enrollment_with_local_renewal_off(
    host: Host, status: str, enrollment: str
) -> None:
    await seed_personal(host, "paid")
    before = await AccessAdapter(host.service).read(host.session, USER_ID)
    assert before is not None and not before.auto_renew_enabled
    record = await mandate(host, status)
    draft = await invitation(host.session)
    service = Memberships(ContractHost(host.service))
    calls = list(host.panel.requests)
    if enrollment == "admin":
        admin = USER_ID + 1
        await user_dal.create_user(host.session, {"user_id": admin})
        await grant_role(host.session, admin, "admin", source="corp_test")
        with pytest.raises(ContractError, match="minishop_corp_renewal_policy_required") as err:
            await service.add(
                host.session,
                admin,
                draft.offer.contract_id,
                AddMembership(request_id=uuid4(), user_id=USER_ID, expected_version=1),
            )
        assert err.value.status == 409
    else:
        result = await service.confirm(host.session, USER_ID, draft)
        assert result.status == 409 and result.error == "minishop_corp_renewal_policy_required"
        assert result.operation is None
    assert await service.current(host.session, USER_ID) is None
    invite = await host.session.get(Invitation, draft.offer.invitation_id)
    assert invite is not None and invite.used_count == invite.reserved_count == 0
    await host.session.refresh(record)
    assert record.status == status and host.panel.requests == calls
    assert await AccessAdapter(host.service).read(host.session, USER_ID) == before


@pytest.mark.parametrize("status", ["active", "past_due"])
async def test_worker_waits_for_platega_cancellation_without_spending_invitation(
    host: Host, status: str
) -> None:
    service = Memberships(ContractHost(host.service))
    draft = await invitation(host.session)
    result = await service.confirm(host.session, USER_ID, draft)
    assert result.operation is not None
    record = await mandate(host, status)
    assert not await execute(host, result.operation.id)
    operation = await host.session.get(Operation, result.operation.id)
    assert operation is not None and operation.state == "retry"
    assert operation.error_code == "minishop_corp_renewal_policy_required"
    invite = await host.session.get(Invitation, draft.offer.invitation_id)
    assert invite is not None and (invite.reserved_count, invite.used_count) == (1, 0)
    await host.session.refresh(record)
    assert record.status == status and not host.panel.requests

    await platega_dal.mark_status(host.session, record, "cancelled")
    assert await execute(host, result.operation.id, due=True)
    current = await service.current(host.session, USER_ID)
    assert current is not None and current.state == "active"
    await host.session.refresh(invite)
    assert (invite.reserved_count, invite.used_count) == (0, 1)


async def test_platega_check_is_account_scoped_and_tracks_existing_members(host: Host) -> None:
    other = USER_ID + 1
    await user_dal.create_user(host.session, {"user_id": other})
    await mandate(host, "active", other)
    await mandate(host, "cancelled")
    await joined(host)
    assert await live_platega_user_ids(host.session, [USER_ID]) == set()
    live = await mandate(host, "past_due")
    assert await live_platega_user_ids(host.session, [USER_ID, other]) == {USER_ID, other}
    await platega_dal.mark_status(host.session, live, "cancelled")
    assert await live_platega_user_ids(host.session, [USER_ID, other]) == {other}
