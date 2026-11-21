export type InterfaceView = "assistant" | "workspace";
export const legacyPages = [
  "home",
  "requests",
  "reviews",
  "attention",
  "new",
  "settings",
  "help",
  "ready",
  "assets",
  "personnel",
  "procurement",
  "finance",
  "rules",
];
const safeId = /^[A-Za-z0-9_-]{1,200}$/;
export function parseRoute(hash: string): string {
  const value = hash.replace(/^#/, "");
  if (value === "/assistant" || value === "assistant") return "assistant";
  if (value.startsWith("/assistant/") && safeId.test(value.slice(11)))
    return "assistant/" + value.slice(11);
  const page = value.startsWith("/workspace/") ? value.slice(11) : value;
  if (legacyPages.includes(page)) return page;
  const match = new RegExp(
    "^(requests|request|personnel)/([A-Za-z0-9_-]{1,200})$",
  ).exec(page);
  return match
    ? (match[1] === "personnel" ? "personnel/" : "request/") + match[2]
    : "home";
}
export function routeHash(page: string): string {
  if (page === "assistant" || page.startsWith("assistant/")) return "#/" + page;
  return (
    "#/workspace/" +
    (page.startsWith("request/") ? "requests/" + page.slice(8) : page)
  );
}
export function viewOf(page: string): InterfaceView {
  return page === "assistant" || page.startsWith("assistant/")
    ? "assistant"
    : "workspace";
}
function preferenceKey(tenant: string, subject: string) {
  return (
    "caseflow:view:v1:" +
    encodeURIComponent(tenant) +
    ":" +
    encodeURIComponent(subject)
  );
}
export function readView(
  tenant: string,
  subject: string,
): InterfaceView | undefined {
  try {
    const value = localStorage.getItem(preferenceKey(tenant, subject));
    return value === "assistant" || value === "workspace" ? value : undefined;
  } catch {
    return undefined;
  }
}
export function saveView(tenant: string, subject: string, view: InterfaceView) {
  try {
    localStorage.setItem(preferenceKey(tenant, subject), view);
  } catch {
    /* Storage is optional. */
  }
}
