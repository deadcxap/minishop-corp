"""Exercise the Minishop 3.9 audience contract through its native HTTP routes."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from uuid import uuid4

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from bot.app.web.admin_api_impl.auth import admin_auth_middleware
from bot.app.web.admin_api_impl.broadcast import (
    admin_broadcast_audience_counts_route,
    admin_broadcast_route,
)
from bot.app.web.context import I18N, SESSION_FACTORY, SETTINGS, SUBSCRIPTION_SERVICE
from bot.app.web.webapp.assets import _csrf_protection_middleware
from bot.middlewares.i18n import JsonI18n
from bot.plugins.spec import WEB_SCOPE_WEBAPP, PluginContext
from bot.services.account_roles import grant_role
from bot.services.audience_segmentation import AudienceProvider, AudienceSegmentationService
from minishop_corp import plugin
from minishop_corp.broadcasts import SelectBroadcastAudience, contract_target, select_audience
from minishop_corp.integration.access import AccessAdapter
from minishop_corp.integration.access_types import PeriodAccess
from minishop_corp.storage.schema import Revision
from sqlalchemy import delete

from .conftest import USER_ID, Host
from .test_broadcasts import add_member, services
from .test_contracts import authorization
from .test_storage import seed_contract

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        find_spec("bot.app.web.content_audiences") is None,
        reason="These compatibility probes require Minishop 3.9.0",
    ),
]


@pytest_asyncio.fixture(loop_scope="session")
async def native_audiences_client(host: Host) -> AsyncIterator[TestClient]:
    from bot.app.web.admin_api_impl.surveys import admin_survey_publish_route
    from bot.app.web.admin_api_impl.user_broadcast_audiences import (
        admin_user_broadcast_audiences_patch_route,
    )
    from bot.app.web.home_banners import admin_home_banner_save_route, home_banners_route
    from bot.app.web.webapp.surveys import user_surveys_route

    await grant_role(host.session, USER_ID, "admin", source="corp_390_fixture")
    sessions, _ = services(host)
    context = PluginContext(
        host.settings,
        session_factory=sessions,
        services={
            "audience_segmentation_service": AudienceSegmentationService(
                sessions, settings=host.settings, panel_service=host.service.panel_service
            ),
        },
    )
    plugin.setup(context)
    app = web.Application(middlewares=[_csrf_protection_middleware, admin_auth_middleware])
    app[SETTINGS], app[SUBSCRIPTION_SERVICE], app[SESSION_FACTORY] = (
        host.settings,
        host.service,
        sessions,
    )
    app[I18N] = JsonI18n(str(plugin.locales_dir()), default="en")
    plugin.setup_web(context, app, scope=WEB_SCOPE_WEBAPP)
    app.router.add_get(
        "/api/admin/broadcast/audience-counts", admin_broadcast_audience_counts_route
    )
    app.router.add_post("/api/admin/broadcast", admin_broadcast_route)
    app.router.add_post("/api/admin/home/banners", admin_home_banner_save_route)
    app.router.add_get("/api/home/banners", home_banners_route)
    app.router.add_post("/api/admin/surveys", admin_survey_publish_route)
    app.router.add_get("/api/surveys", user_surveys_route)
    app.router.add_patch(
        "/api/admin/users/{user_id}/broadcast-audiences", admin_user_broadcast_audiences_patch_route
    )
    async with TestClient(TestServer(app)) as client:
        yield client


async def set_excluded(
    client: TestClient, host: Host, user_id: int, target: str, *, excluded: bool = True
) -> None:
    response = await client.patch(
        f"/api/admin/users/{user_id}/broadcast-audiences",
        headers=authorization(host),
        json={"action": "exclude" if excluded else "include", "target": target},
    )
    assert response.status == 200, await response.text()


async def test_local_counts_advertise_corporate_audience_without_panel(
    native_audiences_client: TestClient, host: Host
) -> None:
    client = native_audiences_client
    contract = await seed_contract(host.session)
    target = contract_target(contract.id)
    await add_member(host, contract, 1)
    omitted = await add_member(host, contract, 2)
    await set_excluded(client, host, omitted, target)
    # The local route is the first discovery call and must not consult the panel.
    host.panel.fail_devices = True
    response = await client.get(
        "/api/admin/broadcast/audience-counts?scope=local", headers=authorization(host)
    )
    assert response.status == 200, await response.text()
    payload = await response.json()
    assert [row["target"] for row in payload["audiences"]].count(target) == 1
    assert payload["counts"][target] == 1
    assert payload["counts"]["active_never_connected"] is None
    assert not host.panel.requests


async def test_native_broadcast_schedules_corporate_and_client_rule_recipients(
    native_audiences_client: TestClient, host: Host
) -> None:
    corporate = await seed_contract(host.session)
    other = await seed_contract(host.session)
    await add_member(host, corporate, 1, telegram_id=810001)
    adapter = AccessAdapter(host.service)
    for offset, version in ((2, "1.1"), (3, "2.5")):
        user = await add_member(host, other, offset, telegram_id=810000 + offset)
        state = await adapter.assign_period(
            host.session, user, PeriodAccess(other.tariff_key, other.ends_at)
        )
        host.panel.devices[state.panel_user_uuid] = [
            {"hwid": f"device-{offset}", "platform": "Windows", "userAgent": f"Happ/{version}"}
        ]
    target = contract_target(corporate.id)
    response = await native_audiences_client.post(
        "/api/admin/broadcast",
        headers=authorization(host),
        json={
            "target": target,
            "targets": [target, "client:happ:lt:2.0:os:windows"],
            "texts": {"en": "Group and client audience"},
            "channels": ["telegram"],
            "scheduled_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
    )
    assert response.status == 200, await response.text()
    broadcast = (await response.json())["broadcast"]
    assert broadcast["status"] == "scheduled" and broadcast["recipient_count"] == 2


@pytest.mark.parametrize("content", ["banner", "survey"])
async def test_targeted_content_respects_live_membership_and_native_exclusions(
    native_audiences_client: TestClient, host: Host, content: str
) -> None:
    client = native_audiences_client
    first = await seed_contract(host.session)
    second = await seed_contract(host.session)
    other = await seed_contract(host.session)
    member = await add_member(host, first, 1)
    outsider = await add_member(host, other, 2)
    target = (
        contract_target(first.id)
        if content == "banner"
        else await select_audience(
            host.session, SelectBroadcastAudience(contract_ids=[first.id, second.id])
        )
    )
    service = client.app["audience_segmentation_service"]

    async def native_users() -> list[int]:
        return [USER_ID]

    service.register_provider(AudienceProvider("other.audience", "other", "Other", native_users))
    admin_headers = authorization(host)
    draft: dict[str, object] = {"audience_targets": [target, "other.audience"]}
    if content == "banner":
        admin_path, customer_path, field = "/api/admin/home/banners", "/api/home/banners", "banners"
        draft.update(enabled=True, tone="info", texts={"en": {"title": "Corporate news"}})
    else:
        admin_path, customer_path, field = "/api/admin/surveys", "/api/surveys", "surveys"
        draft.update(request_key=str(uuid4()), question="Corporate survey?", options=["Yes", "No"])
    response = await client.post(admin_path, headers=admin_headers, json=draft)
    assert response.status == 200, await response.text()

    async def visible(user_id: int) -> bool:
        response = await client.get(customer_path, headers=authorization(host, user_id))
        assert response.status == 200, await response.text()
        return bool((await response.json())[field])

    assert await visible(member)
    assert await visible(USER_ID)
    assert not await visible(outsider)
    await set_excluded(client, host, member, target)
    assert not await visible(member)
    if content == "survey":
        await set_excluded(client, host, member, target, excluded=False)
        assert await visible(member)
        # A selection with a deleted contract must not silently narrow to the remaining one.
        await host.session.execute(delete(Revision).where(Revision.contract_id == second.id))
        await host.session.delete(second)
        await host.session.flush()
        assert not await visible(member)
        assert await visible(USER_ID)
    missing = {**draft, "audience_targets": [contract_target(uuid4())]}
    response = await client.post(admin_path, headers=admin_headers, json=missing)
    assert response.status == 400 and (await response.json())["error"] == "invalid_audience"
