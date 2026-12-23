// Test helpers: synthetic fixtures only. The test-only /__test routes talk to the disposable docs-api directly.
import { expect } from "@playwright/test";

const API = `http://127.0.0.1:${process.env.BT_API_PORT || 8610}`;
let counter = 0;
export const unique = (label) => `${label}-${Date.now().toString(36)}${(counter++).toString(36)}`;

async function post(path, body, headers = {}) {
  const response = await fetch(API + path, { method: "POST", headers: { "content-type": "application/json", ...headers }, body: JSON.stringify(body) });
  if (!response.ok) throw new Error(`${path} -> ${response.status} ${await response.text()}`);
  return response.json();
}
export const newToken = async (name = "browser-test") => (await post("/__test/token", { name })).token;
export const seedPage = (path, content, title) => post("/__test/page", { path, content, title: title || path });
export async function dbRow(resourceId) {
  const response = await fetch(`${API}/__test/page/${resourceId}`);
  if (!response.ok) throw new Error(`row ${resourceId} -> ${response.status}`);
  return response.json();
}
/** Another editor publishes through the real, revision-bound API. Returns the new revision. */
export async function otherEditorReplaces(token, page, content) {
  const response = await fetch(`${API}/api/v1/pages/${page.resource_id}/replace`, {
    method: "POST",
    headers: { "content-type": "application/json", authorization: `Bearer ${token}`, "idempotency-key": "other-" + unique("k") },
    body: JSON.stringify({ expected_revision: page.revision, content, purpose: "concurrent editor (browser test)" }),
  });
  expect(response.status, await response.clone().text()).toBe(200);
  return (await dbRow(page.resource_id)).revision;
}

/** Keyboard-only reach: press Tab (or Shift+Tab) until `locator` holds focus. Fails if it never does. */
export async function tabTo(page, locator, { back = false, max = 120 } = {}) {
  const handle = await locator.elementHandle();
  if (!handle) throw new Error("tabTo: target not found");
  for (let i = 0; i < max; i++) {
    if (await handle.evaluate((el) => el === document.activeElement || el.contains(document.activeElement))) return i;
    await page.keyboard.press(back ? "Shift+Tab" : "Tab");
  }
  throw new Error(`tabTo: target not reachable by keyboard within ${max} presses`);
}

/** A focused control must show an indicator: a non-suppressed outline or a box-shadow ring. */
export async function expectVisibleFocus(locator) {
  const indicator = await locator.evaluate((el) => {
    const style = getComputedStyle(el);
    const outline = style.outlineStyle !== "none" && parseFloat(style.outlineWidth) > 0;
    const ring = style.boxShadow && style.boxShadow !== "none";
    return { outline, ring, ok: outline || ring };
  });
  expect(indicator.ok, `focused control has no visible focus indicator: ${JSON.stringify(indicator)}`).toBe(true);
}
