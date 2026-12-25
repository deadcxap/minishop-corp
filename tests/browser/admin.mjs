import assert from "node:assert/strict";
import en from "../../locales/en.json" with { type: "json" };
import ru from "../../locales/ru.json" with { type: "json" };
import { fixture, CONTRACT_ID, SQUAD_ID, MINISHOP_ID, TELEGRAM_ID, DIAGNOSTIC_ID } from "../fixtures/admin-api.mjs";

export async function adminCases(browser) {
  let passed = 0;
  for (const language of ["ru", "en"]) for (const width of [375, 1280]) for (const theme of ["light", "dark"]) {
    const page = await browser.newPage({ viewport: { width, height: 900 }, locale: language === "ru" ? "ru-RU" : "en-US" });
    const api = fixture(), errors = [];
    const checkPolling = language === "ru" && theme === "light";
    if (checkPolling) await page.clock.install();
    const t = (key) => (language === "ru" ? ru : en)[`admin_minishop_corp_${key}`];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.context().addCookies([{ name: "rw_webapp_csrf", value: "synthetic-browser-csrf", url: process.env.CORP_PREVIEW_URL }]);
    await page.route("**/api/admin/minishop-corp/**", async (route) => {
      const req = route.request(), method = req.method();
      if (method !== "GET") assert.equal(req.headers()["x-csrf-token"], "synthetic-browser-csrf");
      const result = api.respond(req.url(), method, method === "GET" ? undefined : req.postDataJSON());
      await route.fulfill({ status: result.status, contentType: "application/json", headers: { "X-Corp-Request-ID": DIAGNOSTIC_ID }, body: JSON.stringify(result.payload) });
    });
    const fit = async () => assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    const snap = async (name) => { await fit(); await page.screenshot({ path: `.local/screenshots/admin-${name}-${language}-${width}-${theme}.png`, fullPage: true }); };
    const button = (key, root = page) => root.getByRole("button", { name: t(key), exact: true });
    const tab = (key) => page.getByRole("tab", { name: t(key), exact: true });
    const write = async (control) => {
      const response = page.waitForResponse((r) => r.url().includes("/api/admin/minishop-corp/") && r.request().method() !== "GET");
      await control.click(); await response;
    };
    const ready = async () => { await page.locator('.corp-panel:visible[aria-busy="false"]').waitFor(); };
    await page.goto(`${process.env.CORP_PREVIEW_URL}/?${new URLSearchParams({ audience: "admin", language, theme })}`);
    await page.locator(`[data-contract="${CONTRACT_ID}"]`).waitFor(); await snap("list");
    await page.getByRole("button", { name: api.contracts[0].name, exact: true }).click(); await ready();
    await page.locator('[name="name"]').fill("Updated corporate fixture");
    await button("save").click(); await page.getByRole("dialog").waitFor(); await snap("confirmation");
    await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.equal(api.contracts[0].version, 2); await snap("terms");
    api.contracts[0].manager_user_id = null;
    await button("reload_saved").click(); await ready();
    assert.ok(await page.getByText(t("manager_missing"), { exact: true }).isVisible());
    await snap("manager-deleted");
    await page.locator('[name="name"]').fill("Contract without a manager");
    await button("save").click(); await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.equal(api.contracts[0].manager_user_id, null);
    await page.locator('[name="manager"]').fill(MINISHOP_ID); await button("search").click(); await ready(); await snap("manager-choice"); await button("confirm_manager").click();
    await button("save").click(); await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.equal(api.contracts[0].manager_user_id, 910011);
    // Keyboard navigation activates the next registered tab and loads its content.
    await tab("terms").focus(); await page.keyboard.press("ArrowRight"); await ready();
    assert.equal(await tab("members").getAttribute("aria-selected"), "true");
    await page.getByRole("table", { name: t("members"), exact: true }).locator("img").waitFor(); await snap("members");
    assert.equal(await page.locator('.corp-member .corp-pill').count(), 0);
    Object.assign(api.members[0], { subscription_suspended: true, platega_autopay: true });
    await button("refresh", page.locator("#corp-panel-members")).click();
    const paused = page.locator(`[data-member="${api.members[0].id}"]`);
    await paused.getByText(t("subscription_suspended"), { exact: true }).waitFor();
    await paused.getByText(t("platega_autopay"), { exact: true }).waitFor();
    await snap("paused-member");
    assert.equal(await button("exclude").first().getAttribute("title"), t("exclude"));
    assert.equal(await page.locator(".corp-member script").count(), 0);
    assert.match(await page.locator(".corp-member").last().innerText(), language === "ru" ? /Нет данных/ : /No data/);
    await button("make_manager").first().click(); await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.equal(api.contracts[0].manager_user_id, api.members[0].profile.user_id);
    await snap("member-manager");
    await button("revoke_manager").click(); await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.equal(api.contracts[0].manager_user_id, null); assert.equal(api.members[0].state, "active");
    const actionsWidth = () => page.locator(".corp-members th:last-child").evaluate(node => node.getBoundingClientRect().width);
    const originalActionsWidth = await actionsWidth();
    await page.locator('[name="member_query"]').fill(MINISHOP_ID);
    await button("search", page.locator('#corp-panel-members')).click(); await ready();
    await button("add_member").click(); await snap("add-member-confirmation");
    await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.equal(api.members.length, 3); assert.equal(api.members[2].state, "pending");
    const added = page.locator(`[data-member="${api.members[2].id}"]`);
    const addedActions = added.getByRole("cell").last();
    assert.equal(await added.getByRole("cell").first().getByText(t("state_pending"), { exact: true }).count(), 1);
    assert.equal(await addedActions.getByText(t("state_pending"), { exact: true }).count(), 0);
    assert.equal(await addedActions.getByRole("button").count(), 2);
    assert.equal(await actionsWidth(), originalActionsWidth);
    await snap("member-added");
    if (checkPolling) {
      const query = page.locator('[name="member_query"]');
      await query.fill("Черновик поиска");
      const input = await query.elementHandle();
      await input.evaluate((node) => { node.focus(); node.setSelectionRange(2, 6); });
      const scroll = page.locator("#corp-panel-members .corp-table-scroll");
      const offset = await scroll.evaluate((node) => { node.scrollLeft = 40; return node.scrollLeft; });
      assert.equal(offset > 0, width === 375);
      const added = api.members[2];
      added.state = "active"; added.operation.state = "succeeded";
      const refreshed = page.waitForResponse((reply) => reply.request().method() === "GET" && new URL(reply.url()).pathname.endsWith("/members"));
      await page.clock.fastForward(10_000);
      await refreshed;
      await page.locator(`[data-member="${added.id}"] .corp-member-status`).waitFor({ state: "detached" });
      assert.deepEqual(await input.evaluate((node) => [document.activeElement === node, node.value, node.selectionStart, node.selectionEnd]),
        [true, "Черновик поиска", 2, 6]);
      assert.equal(await scroll.evaluate((node) => node.scrollLeft), offset);
    }
    await button("exclude").first().click(); await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.equal(api.members.length, 3); assert.equal(api.members[0].state, "leaving");
    await tab("invitations").click(); await ready();
    await write(button("generate")); await ready(); assert.equal(api.invitations[0].kind, "single");
    await button("revoke").click(); await write(button("confirm", page.getByRole("dialog"))); await ready();
    await page.locator('[name="kind"]').selectOption("reusable"); await page.locator('[name="use_limit"]').fill("9");
    await write(button("generate")); await ready(); await snap("invitations");
    assert.equal(api.invitations[1].use_limit, 9);
    const invitation = page.locator(`[data-invitation="${api.invitations[1].id}"]`);
    assert.equal(await page.getByRole("table", { name: t("invitations") }).count(), 1);
    assert.doesNotMatch(await invitation.locator("time").innerText(), /UTC|\d:\d/);
    assert.equal(await button("copy_code", invitation).getAttribute("title"), t("copy_code"));
    // Denied clipboard permission must still allow manual copying, including on a narrow table.
    await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: async () => { throw new Error("denied"); } } }));
    await button("copy_link", invitation).click();
    const fallback = invitation.locator('[name="copy_value"]');
    await fallback.waitFor(); assert.equal(await fallback.inputValue(), api.invitations[1].link);
    assert.equal(await fallback.evaluate(node => document.activeElement === node), true);
    await page.keyboard.press("Escape"); assert.equal(await fallback.count(), 0);
    await fit();
    await button("rotate").click(); await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.ok(api.invitations[1].revoked_at); assert.equal(api.invitations[2].use_limit, 9);
    const removedCode = api.invitations[0].id;
    await button("delete_invitation", page.locator(`[data-invitation="${removedCode}"]`)).click();
    await snap("delete-code-confirmation"); await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.ok(!api.invitations.some(row => row.id === removedCode));
    await tab("sync").click(); await ready(); await snap("sync");
    assert.ok(await page.getByText((language === "ru" ? ru : en).minishop_corp_panel_unconfirmed, { exact: true }).isVisible());
    await button("back").click(); await button("new_contract").click(); await ready();
    await page.locator('[name="name"]').fill("New fixture from browser");
    await page.locator('[name="tariff"]').selectOption("corp");
    await page.locator('[name="ends_at"]').fill("2031-12-15");
    await page.locator('[name="squad"]').fill(SQUAD_ID); await button("verify_squad").click(); await ready();
    await page.locator('[name="manager"]').fill(String(TELEGRAM_ID)); await button("search").click(); await ready(); await button("confirm_manager").click(); await write(button("save")); await ready();
    assert.equal(api.contracts.length, 2); assert.equal(api.contracts[1].ends_at, "2031-12-16T00:00:00.000Z");
    await button("clear_manager").click(); await button("save").click(); await write(button("confirm", page.getByRole("dialog"))); await ready();
    assert.equal(api.contracts[1].manager_user_id, null);
    await button("back").click(); await button("new_contract").click(); await ready();
    await page.locator('[name="manager"]').fill("missing@example.invalid"); await button("search").click(); await ready();
    assert.ok((await page.locator(".minishop-corp").innerText()).includes(DIAGNOSTIC_ID));
    await snap("lookup-diagnostic"); await button("clear_manager").click();
    await page.locator('[name="name"]').fill("Admin-only browser fixture"); await page.locator('[name="tariff"]').selectOption("corp");
    await write(button("save")); await ready(); assert.equal(api.contracts[2].manager_user_id, null);
    api.pending = false;
    await button("delete_contract").click(); await snap("delete-subscription-confirmation");
    await write(button("confirm", page.getByRole("dialog")));
    await page.getByRole("button", { name: t("new_contract"), exact: true }).waitFor();
    assert.equal(api.contracts.length, 2); await snap("subscription-deleted");
    assert.deepEqual(errors, []); await fit(); await page.close(); passed++;
  }
  for (const [timezoneId, day, expiry] of [
    ["Europe/Moscow", "2031-10-31", "2031-10-31T21:00:00.000Z"],
    ["America/New_York", "2026-03-08", "2026-03-09T04:00:00.000Z"],
    ["America/New_York", "2026-11-01", "2026-11-02T05:00:00.000Z"],
  ]) {
    const page = await browser.newPage({ timezoneId }), api = fixture();
    await page.route("**/api/admin/minishop-corp/**", async (route) => {
      const req = route.request(), result = api.respond(req.url(), req.method(), req.method() === "GET" ? undefined : req.postDataJSON());
      await route.fulfill({ status: result.status, contentType: "application/json", body: JSON.stringify(result.payload) });
    });
    await page.goto(`${process.env.CORP_PREVIEW_URL}/?audience=admin&language=en`);
    await page.getByRole("button", { name: "Create subscription", exact: true }).click();
    await page.locator('[name="name"]').fill("Calendar fixture");
    await page.locator('[name="tariff"]').selectOption("corp");
    await page.locator('[name="ends_at"]').fill(day);
    await page.locator('[name="manager"]').fill("910011");
    await page.getByRole("button", { name: "Find account", exact: true }).click();
    await page.getByRole("button", { name: "Confirm manager", exact: true }).click();
    assert.ok((await page.locator(".minishop-corp").innerText()).includes(timezoneId));
    const reply = page.waitForResponse((r) => r.request().method() === "POST" && r.url().endsWith("/contracts"));
    await page.getByRole("button", { name: "Save", exact: true }).click(); await reply;
    assert.equal(api.contracts[1].ends_at, expiry);
    await page.close(); passed++;
  }
  return passed;
}
