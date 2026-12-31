import { afterAll, afterEach, beforeAll, expect, test } from "bun:test";
import { GlobalRegistrator } from "@happy-dom/global-registrator";
import {
  readSettingsLayoutPreference,
  writeSettingsLayoutPreference,
} from "./copilot-preferences";

const STORAGE_KEY = "darbot:copilot:preferences";

beforeAll(() => GlobalRegistrator.register());
afterEach(() => localStorage.clear());
afterAll(() => GlobalRegistrator.unregister());

test("settings layout defaults to floating and round-trips both choices", () => {
  expect(readSettingsLayoutPreference()).toBe("floating");

  writeSettingsLayoutPreference("integrated");
  expect(readSettingsLayoutPreference()).toBe("integrated");

  writeSettingsLayoutPreference("floating");
  expect(readSettingsLayoutPreference()).toBe("floating");
});

test("unknown stored settings layouts fall back to floating", () => {
  localStorage.setItem(
    STORAGE_KEY,
    JSON.stringify({ settingsLayout: "sideways" }),
  );
  expect(readSettingsLayoutPreference()).toBe("floating");
});

test("partial preference writes preserve fields from a legacy preference blob", () => {
  localStorage.setItem(
    STORAGE_KEY,
    JSON.stringify({ legacyDisplayMode: "compact", settingsLayout: "floating" }),
  );

  writeSettingsLayoutPreference("integrated");

  expect(JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "null")).toMatchObject({
    legacyDisplayMode: "compact",
    settingsLayout: "integrated",
  });
});
