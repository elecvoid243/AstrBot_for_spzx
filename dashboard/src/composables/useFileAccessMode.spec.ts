import { expect, it, vi } from "vitest";
import { useFileAccessMode } from "./useFileAccessMode";

const error = vi.hoisted(() => vi.fn());
const response = { data: { status: "error", message: "Could not confirm termination" } };
vi.mock("@/utils/toast", () => ({ useToast: () => ({ error }) }));
vi.mock("@/api/v1", () => ({
  fileAccessApi: { set: async () => response, setRoots: async () => response },
}));

it("shows shutdown warnings and requests a refresh after tightening", async () => {
  const access = useFileAccessMode();
  expect(await access.setMode("test", "readonly")).toBe(false);
  expect(await access.setRoots("test", [])).toBe(false);
  expect(error).toHaveBeenCalledTimes(2);
  expect(error).toHaveBeenCalledWith(response.data.message);
});
