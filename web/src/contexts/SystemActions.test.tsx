// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "@/lib/api";
import { I18nProvider } from "@/i18n";
import { SystemActionsProvider } from "./SystemActions";
import { useSystemActions } from "./useSystemActions";

vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);

function RestartButton() {
  const { runAction, isBusy } = useSystemActions();
  return <button disabled={isBusy} onClick={() => void runAction("restart")}>Restart</button>;
}

const container = document.createElement("div");
let root: ReturnType<typeof createRoot>;
afterEach(async () => {
  await act(async () => root?.unmount());
  container.remove();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

async function render() {
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root.render(
    <I18nProvider><SystemActionsProvider><RestartButton /></SystemActionsProvider></I18nProvider>,
  ));
}

it("shows a failed child on every restart attempt, including retry without closing the log", async () => {
  vi.useFakeTimers();
  vi.spyOn(api, "restartGateway").mockResolvedValue({ ok: true, name: "gateway-restart", pid: 123 });
  const status = vi.spyOn(api, "getActionStatus").mockResolvedValue({
    name: "gateway-restart", pid: 123, running: false, exit_code: 78,
    lines: ["Restart refused by supervisor"],
  });
  await render();
  const button = container.querySelector("button")!;
  await act(async () => button.click());
  expect(document.body.textContent).toContain("exit 78");
  expect(button.disabled).toBe(false);
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  status.mockResolvedValue({
    name: "gateway-restart", pid: 124, running: true, exit_code: null, lines: [],
  });
  await act(async () => button.click());
  expect(status).toHaveBeenCalledTimes(2);
  status.mockResolvedValue({
    name: "gateway-restart", pid: 124, running: false, exit_code: 1,
    lines: ["Supervisor did not relaunch the gateway"],
  });
  await act(async () => vi.advanceTimersByTimeAsync(1500));
  expect(document.body.textContent).toContain("exit 1");
  expect(button.disabled).toBe(false);
  vi.mocked(api.restartGateway).mockRejectedValue(new Error("Restart permission denied"));
  await act(async () => button.click());
  expect(document.body.textContent).toContain("Restart permission denied");
  expect(button.disabled).toBe(false);
});

it("surfaces a refused POST without entering the polling/busy state", async () => {
  vi.spyOn(api, "restartGateway").mockRejectedValue(new Error("Restart permission denied"));
  const status = vi.spyOn(api, "getActionStatus");
  await render();
  const button = container.querySelector("button")!;
  await act(async () => button.click());
  expect(document.body.textContent).toContain("Restart permission denied");
  expect(button.disabled).toBe(false);
  expect(status).not.toHaveBeenCalled();
});
