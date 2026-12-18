/**
 * "Open Settings at this group" from another page. Settings is unmounted
 * while another page shows, so the request waits here until the panel mounts
 * and takes it (or, when Settings is already open, the event tells it now).
 */
export type SettingsTab = "engine" | "features" | "appearance";
export type SettingsRequest = { tab: SettingsTab; group: string };

let pending: SettingsRequest | null = null;

export function openSettingsAt(tab: SettingsTab, group: string) {
  pending = { tab, group };
  window.dispatchEvent(new CustomEvent("settings-open"));
  window.dispatchEvent(new CustomEvent("navigate-section", { detail: "settings" }));
}

export function takeSettingsRequest(): SettingsRequest | null {
  const request = pending;
  pending = null;
  return request;
}
