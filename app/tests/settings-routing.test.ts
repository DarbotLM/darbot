import { expect, test } from "bun:test";
import { fileURLToPath } from "node:url";

test("settings routing integration", () => {
  // Base UI detects the DOM at import time; isolate this browser test from other suites' imports.
  const result = Bun.spawnSync({
    cmd: [
      process.execPath,
      "test",
      fileURLToPath(
        new URL("./settings-routing.integration.tsx", import.meta.url),
      ),
      "--timeout",
      "20000",
    ],
    stdout: "pipe",
    stderr: "pipe",
  });
  expect({
    exitCode: result.exitCode,
    output:
      result.exitCode === 0 ? "" : new TextDecoder().decode(result.stderr),
  }).toEqual({ exitCode: 0, output: "" });
}, 60000);
