// Journeys B, C, D: the inline editor on a rendered docs page. Keyboard only; the page, the docs-api and the
// publication contract are real, the content is synthetic.
import { test, expect } from "@playwright/test";
import { newToken, seedPage, dbRow, otherEditorReplaces, unique, tabTo, expectVisibleFocus } from "./lib.mjs";

const BASE = "# Inline journey\n\nOriginal paragraph.\n";
// Toast UI returns Markdown without a trailing newline, so only this form is an exact round trip (no discard prompt).
const ROUND_TRIP = "# Inline journey\n\nOriginal paragraph.";

async function openPage(page, token, name) {
  await page.addInitScript((value) => sessionStorage.setItem("docplane-token", value), token);
  await page.goto(`/bt/${name}/`);
  const edit = page.getByRole("button", { name: /Edit/ }).first();
  await expect(edit).toBeVisible();
  return edit;
}
async function startEditing(page, edit) {
  await tabTo(page, edit);
  await expectVisibleFocus(edit);
  await page.keyboard.press("Enter");
  await expect(page.locator(".dp-inline-toolbar")).toBeVisible();
}
const toolbarButton = (page, action) => page.locator(`.dp-inline-toolbar [data-action="${action}"]`);
const status = (page) => page.locator(".dp-inline-toolbar").getByRole("status");
async function typeAtEnd(page, text) {
  await page.locator(".dp-inline-editor .ProseMirror:visible").first().click();
  await page.keyboard.press("ControlOrMeta+End");
  await page.keyboard.type(text);
}
async function editorText(page) { return page.locator(".dp-inline-editor").innerText(); }

test("B. inline editing: mode switching, accessible state, cancellation and focus restoration", async ({ page }) => {
  const token = await newToken();
  const name = unique("inb");
  await seedPage(`bt/${name}.md`, ROUND_TRIP, "Inline B " + name);
  const edit = await openPage(page, token, name);
  await startEditing(page, edit);

  // Mode state is exposed, not only painted.
  const visual = toolbarButton(page, "visual"), source = toolbarButton(page, "source");
  await expect(visual).toHaveAttribute("aria-pressed", "true");
  await expect(source).toHaveAttribute("aria-pressed", "false");
  await expect(status(page)).toHaveText("Visual editing mode");

  // Cancel without changes: no prompt, article restored, focus returns to the edit control that opened it.
  await page.keyboard.press("Escape");
  await tabTo(page, toolbarButton(page, "cancel"));
  await expectVisibleFocus(toolbarButton(page, "cancel"));
  await page.keyboard.press("Enter");
  await expect(page.locator(".dp-inline-toolbar")).toHaveCount(0);
  await expect(page.locator("article h1")).toContainText("Rendered " + name);
  await expect(edit).toBeEnabled();
  await expect(edit).toBeFocused();

  // Second session: switch modes by keyboard; the state is exposed, not only painted.
  await startEditing(page, edit);
  await page.keyboard.press("Escape");
  await tabTo(page, source);
  await expectVisibleFocus(source);
  await page.keyboard.press("Enter");
  await expect(source).toHaveAttribute("aria-pressed", "true");
  await expect(visual).toHaveAttribute("aria-pressed", "false");
  await expect(status(page)).toHaveText("Markdown source mode");
  await expect(page.locator(".dp-inline-editor")).toContainText("# Inline journey");

  // The Markdown editor must not trap the keyboard: Escape returns to the toolbar.
  await page.keyboard.press("Escape");
  await expect(source).toBeFocused();
  await tabTo(page, visual, { back: true });
  await page.keyboard.press("Enter");
  await expect(visual).toHaveAttribute("aria-pressed", "true");
  await expect(status(page)).toHaveText("Visual editing mode");

  // Leave the second session (a Source round trip may normalise Markdown, so a discard prompt is allowed here).
  const acceptAny = (d) => d.accept();
  page.on("dialog", acceptAny);
  await page.keyboard.press("Escape");
  await tabTo(page, toolbarButton(page, "cancel"));
  await page.keyboard.press("Enter");
  await expect(page.locator(".dp-inline-toolbar")).toHaveCount(0);
  page.off("dialog", acceptAny);
  await expect(edit).toBeFocused();

  // Cancel with changes asks first; declining keeps the work, accepting restores and returns focus again.
  await startEditing(page, edit);
  await typeAtEnd(page, " Unpublished words.");
  await page.keyboard.press("Escape");
  await tabTo(page, toolbarButton(page, "cancel"));
  const prompts = [];
  page.once("dialog", (d) => { prompts.push(d.message()); d.dismiss(); });
  await page.keyboard.press("Enter");
  await expect(page.locator(".dp-inline-toolbar")).toBeVisible();
  expect(await editorText(page)).toContain("Unpublished words.");
  page.once("dialog", (d) => { prompts.push(d.message()); d.accept(); });
  await page.keyboard.press("Enter");
  await expect(page.locator(".dp-inline-toolbar")).toHaveCount(0);
  expect(prompts).toEqual(["Discard your unpublished changes?", "Discard your unpublished changes?"]);
  await expect(edit).toBeFocused();
});

test("B2. inline dialogs have accessible names, and the token dialog is keyboard operable", async ({ page }) => {
  const token = await newToken();
  const name = unique("inb2");
  await seedPage(`bt/${name}.md`, BASE, "Inline B2 " + name);
  await page.goto(`/bt/${name}/`);
  const edit = page.getByRole("button", { name: /Edit/ }).first();
  await tabTo(page, edit);
  await page.keyboard.press("Enter");

  const auth = page.getByRole("dialog", { name: "Editing on the fabric" });
  await expect(auth).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(auth).toHaveCount(0);
  await expect(edit).toBeEnabled();
  await expect(edit).toBeFocused();

  await page.keyboard.press("Enter");
  await expect(auth).toBeVisible();
  const toggle = auth.getByRole("button", { name: "Use a contributor token instead" });
  await tabTo(page, toggle);
  await page.keyboard.press("Enter");
  const tokenField = auth.getByLabel("Contributor token");
  await expect(tokenField).toBeFocused();
  await page.keyboard.type(token);
  await page.keyboard.press("Enter");
  await expect(page.locator(".dp-inline-toolbar")).toBeVisible();

  await typeAtEnd(page, " Dialog name check.");
  await page.keyboard.press("Escape");
  await tabTo(page, toolbarButton(page, "publish"));
  await page.keyboard.press("Enter");
  const publishing = page.getByRole("dialog", { name: "Review and publish" });
  await expect(publishing).toBeVisible();
  await expect(publishing.getByLabel("Purpose")).toBeFocused();
});

test("C. inline diff and a successful revision-bound publication", async ({ page }) => {
  const token = await newToken();
  const name = unique("inc");
  const seeded = await seedPage(`bt/${name}.md`, BASE, "Inline C " + name);
  const edit = await openPage(page, token, name);
  const replaces = [];
  page.on("request", (r) => { if (r.url().endsWith(`/pages/${seeded.resource_id}/replace`)) replaces.push({ headers: r.headers(), body: JSON.parse(r.postData() || "{}") }); });

  await startEditing(page, edit);
  await typeAtEnd(page, " Published by keyboard.");
  await page.keyboard.press("Escape");
  await tabTo(page, toolbarButton(page, "publish"));
  await page.keyboard.press("Enter");

  const dialog = page.getByRole("dialog", { name: "Review and publish" });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator(".dp-inline-diff")).toContainText("Published by keyboard.");
  const publish = dialog.getByRole("button", { name: "Publish" });
  await expect(publish).toBeDisabled();            // no purpose yet
  await page.keyboard.type("Keyboard publication journey");
  await expect(publish).toBeEnabled();
  await tabTo(page, publish);
  await expectVisibleFocus(publish);
  await page.keyboard.press("Enter");

  await expect.poll(async () => (await dbRow(seeded.resource_id)).version, { timeout: 15_000 }).toBe(seeded.version + 1);
  const row = await dbRow(seeded.resource_id);
  expect(row.content).toContain("Published by keyboard.");
  expect(row.revision).not.toBe(seeded.revision);
  expect(replaces).toHaveLength(1);
  expect(replaces[0].body.expected_revision).toBe(seeded.revision);
  expect(replaces[0].headers["idempotency-key"]).toMatch(/^inline-replace-/);
  expect(replaces[0].body.purpose).toBe("Keyboard publication journey");
});

test("D. stale revision is refused, unpublished Markdown survives, manual rebase publishes against the latest revision", async ({ page }) => {
  const token = await newToken();
  const name = unique("ind");
  const seeded = await seedPage(`bt/${name}.md`, BASE, "Inline D " + name);
  const edit = await openPage(page, token, name);
  const replaces = [];
  page.on("request", (r) => { if (r.url().endsWith(`/pages/${seeded.resource_id}/replace`)) replaces.push({ status: null, body: JSON.parse(r.postData() || "{}") }); });

  await startEditing(page, edit);
  await typeAtEnd(page, " My unpublished sentence.");

  // Someone else publishes first, through the real revision-bound API.
  const otherRevision = await otherEditorReplaces(token, seeded, BASE + "\nOther editor paragraph.\n");

  await page.keyboard.press("Escape");
  await tabTo(page, toolbarButton(page, "publish"));
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Review and publish" });
  await expect(dialog.getByLabel("Purpose")).toBeFocused();   // the dialog loads its diff first; type only once it is ready
  await page.keyboard.type("Attempt on a stale revision");
  await tabTo(page, dialog.getByRole("button", { name: "Publish" }));
  await page.keyboard.press("Enter");

  // Refused and announced; nothing overwritten.
  await expect(status(page)).toContainText("This page changed while you were editing");
  await expect(page.locator(".dp-inline-notice")).toBeVisible();
  await expect(toolbarButton(page, "publish")).toBeFocused();   // focus is not lost when the dialog closes
  let row = await dbRow(seeded.resource_id);
  expect(row.revision).toBe(otherRevision);
  expect(row.content).toContain("Other editor paragraph.");
  expect(row.content).not.toContain("My unpublished sentence.");
  expect(replaces).toHaveLength(1);
  expect(replaces[0].body.expected_revision).toBe(seeded.revision);

  // The unpublished work is still in the editor, visible in Source for copying.
  await tabTo(page, toolbarButton(page, "source"), { back: true });
  await page.keyboard.press("Enter");
  await expect(page.locator(".dp-inline-editor")).toContainText("My unpublished sentence.");
  await page.keyboard.press("Escape");
  await expect(toolbarButton(page, "source")).toBeFocused();
  const myWork = (await editorText(page)).match(/My unpublished sentence\./)[0];

  // Manual rebase: discard, reopen on the latest revision, reapply by hand, publish.
  await page.keyboard.press("Escape");
  await tabTo(page, toolbarButton(page, "cancel"));
  page.once("dialog", (d) => d.accept());
  await page.keyboard.press("Enter");
  await expect(edit).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator(".dp-inline-toolbar")).toBeVisible();
  await expect(page.locator(".dp-inline-editor")).toContainText("Other editor paragraph.");
  await typeAtEnd(page, " " + myWork);
  await page.keyboard.press("Escape");
  await tabTo(page, toolbarButton(page, "publish"));
  await page.keyboard.press("Enter");
  await expect(dialog.getByLabel("Purpose")).toBeFocused();
  await page.keyboard.type("Rebased on the latest revision");
  await tabTo(page, dialog.getByRole("button", { name: "Publish" }));
  await page.keyboard.press("Enter");

  await expect.poll(async () => (await dbRow(seeded.resource_id)).revision, { timeout: 15_000 }).not.toBe(otherRevision);
  row = await dbRow(seeded.resource_id);
  expect(row.content).toContain("Other editor paragraph.");
  expect(row.content).toContain("My unpublished sentence.");
  expect(replaces).toHaveLength(2);
  expect(replaces[1].body.expected_revision).toBe(otherRevision);
});
