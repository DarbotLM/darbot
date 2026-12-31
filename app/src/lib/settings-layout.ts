export const SETTINGS_LAYOUT_STORAGE_KEY = "darbot-settings-layout";

export type SettingsLayout = "floating" | "integrated";

export function parseStoredSettingsLayout(
  value: string | null,
): SettingsLayout {
  return value === "integrated" ? "integrated" : "floating";
}

export function applySettingsLayout(
  layout: SettingsLayout,
  effects: { setStoredValue: (key: string, value: string) => void },
) {
  effects.setStoredValue(SETTINGS_LAYOUT_STORAGE_KEY, layout);
}
