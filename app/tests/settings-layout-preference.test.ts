import { describe, expect, test } from "bun:test";
import {
  applySettingsLayout,
  parseStoredSettingsLayout,
  SETTINGS_LAYOUT_STORAGE_KEY,
} from "../src/lib/settings-layout";

describe("settings layout preference", () => {
  test("defaults to floating for missing and unknown values", () => {
    expect(parseStoredSettingsLayout(null)).toBe("floating");
    expect(parseStoredSettingsLayout("other")).toBe("floating");
  });

  test("round trips both layouts", () => {
    const stored = new Map<string, string>();
    for (const layout of ["integrated", "floating"] as const) {
      applySettingsLayout(layout, {
        setStoredValue: (key, value) => stored.set(key, value),
      });
      expect(
        parseStoredSettingsLayout(
          stored.get(SETTINGS_LAYOUT_STORAGE_KEY) ?? null,
        ),
      ).toBe(layout);
    }
  });
});
