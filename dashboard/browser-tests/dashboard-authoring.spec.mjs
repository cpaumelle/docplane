// Journey A: dashboard authoring, keyboard only (connection, search, selection, Markdown edit, diff,
// change creation, validation, publication) with the accessibility properties #52 asks about.
import { test, expect } from "@playwright/test";
import { newToken, seedPage, dbRow, unique, tabTo, expectVisibleFocus } from "./lib.mjs";

test("A. dashboard authoring is operable by keyboard alone, with named controls and announced status", async ({ page }) => {
  const token = await newToken();
  const name = unique("dash");
  const seeded = await seedPage(`bt/${name}.md`, "# Dashboard journey\n\nOriginal paragraph.\n", `Dashboard journey ${name}`);

  await page.goto("/");

  // The pre-connection state is announced through a live region.
  await expect(page.getByRole("status").filter({ hasText: "Contributor token required" })).toBeVisible();

  // Token input: named, and reachable (the fallback <details> is opened with the keyboard if closed).
  const tokenInput = page.getByLabel("Contributor bearer token");
  await expect(tokenInput).toHaveCount(1);
  if (!(await tokenInput.isVisible())) {
    await tabTo(page, page.locator("#auth-fallback > summary"));
    await page.keyboard.press("Enter");
  }
  await tabTo(page, tokenInput);
  await expectVisibleFocus(tokenInput);
  await page.keyboard.type(token);
  await tabTo(page, page.getByRole("button", { name: "Connect", exact: true }));
  await expectVisibleFocus(page.getByRole("button", { name: "Connect", exact: true }));
  await page.keyboard.press("Enter");
  await expect(page.locator("#identity")).not.toBeEmpty();

  // Navigate to Author with the keyboard.
  const authorNav = page.locator('.nav[data-view="authoring"]');
  await tabTo(page, authorNav);
  await expectVisibleFocus(authorNav);
  await page.keyboard.press("Enter");

  // The authoring status is a live region: its changes are announced.
  const status = page.locator("#authoring-status");
  await expect(status).toHaveAttribute("role", "status");

  // Search and select.
  await tabTo(page, page.locator("#authoring-query"));
  await page.keyboard.type(name);
  await tabTo(page, page.locator("#authoring-search"));
  await page.keyboard.press("Enter");
  const result = page.locator(".authoring-result", { hasText: `bt/${name}.md` });
  await expect(result).toHaveCount(1);
  await tabTo(page, result);
  await expectVisibleFocus(result);
  await page.keyboard.press("Enter");
  await expect(page.getByRole("status").filter({ hasText: "Editing revision-bound source" })).toBeVisible();

  // Markdown editing: named editor, typed by keyboard; the diff updates.
  const editor = page.getByRole("textbox", { name: "Markdown source" });
  await tabTo(page, editor);
  await page.keyboard.press("ControlOrMeta+End");
  await page.keyboard.type("\nAdded by keyboard.\n");
  await expect(page.locator("#authoring-diff")).toContainText("Added by keyboard.");

  // Purpose, create change, validate, publish: every step by keyboard, each result announced.
  const purpose = page.locator("#authoring-purpose");
  await tabTo(page, purpose);
  await page.keyboard.type("Keyboard journey publication");
  for (const [id, announced] of [["authoring-propose", "Change created"], ["authoring-validate", "Ready to publish"], ["authoring-publish", "Published"]]) {
    const button = page.locator(`#${id}`);
    await expect(button).toBeEnabled();
    await tabTo(page, button);
    await expectVisibleFocus(button);
    await page.keyboard.press("Enter");
    await expect(page.getByRole("status").filter({ hasText: announced }).first()).toBeVisible();
  }

  const row = await dbRow(seeded.resource_id);
  expect(row.content).toContain("Added by keyboard.");
  expect(row.revision).not.toBe(seeded.revision);
  expect(row.version).toBe(seeded.version + 1);
});
