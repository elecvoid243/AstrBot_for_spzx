import { beforeEach, describe, expect, it, vi } from "vitest";

const getMock = vi.fn();
vi.mock("@/api/v1", () => ({
  chatApi: {
    browseHostDirectories: (...args: unknown[]) => getMock(...args),
  },
}));

import {
  parentOf,
  buildBreadcrumbs,
  useDirectoryBrowser,
} from "./useDirectoryBrowser";

function dirEntry(name: string, path: string) {
  return { name, path };
}

function dirResponse(
  path: string,
  entries: ReturnType<typeof dirEntry>[],
  { truncated = false } = {},
) {
  return { data: { status: "ok", data: { path, entries, truncated } } };
}

function mockApi(
  listing: (path: string) => unknown,
  home = "/home/user",
  drivesList: string[] = ["C:\\"],
) {
  getMock.mockImplementation(async ({ path = home, drives }) =>
    drives ? { data: { data: { drives: drivesList } } } : listing(path),
  );
}

beforeEach(() => {
  getMock.mockReset();
});

describe("useDirectoryBrowser navigation", () => {
  it("opens the host home directory by default", async () => {
    mockApi(() => dirResponse("/home/user", [dirEntry("proj", "/home/user/proj")]));
    const result = useDirectoryBrowser();
    await result.goHome();
    expect(result.currentPath.value).toBe("/home/user");
    expect(result.entries.value).toHaveLength(1);
    expect(result.entries.value[0].name).toBe("proj");
    expect(result.error.value).toBeNull();
  });

  it("goUp navigates to the parent; at a drive root opens the drive list", async () => {
    mockApi(
      (path) => dirResponse(path, [dirEntry("sub", `${path}\\sub`)]),
      "C:\\Users",
      ["C:\\", "D:\\"],
    );
    const result = useDirectoryBrowser();
    await result.goHome();
    expect(result.currentPath.value).toBe("C:\\Users");
    // Not a root yet → goUp moves to the drive root "C:\".
    await result.goUp();
    expect(result.currentPath.value).toBe("C:\\");
    expect(result.isAtRoot.value).toBe(true);
    expect(result.canGoUp.value).toBe(true);
    // At a Windows drive root, goUp opens the "This PC" drive list.
    await result.goUp();
    expect(result.computerMode.value).toBe(true);
    expect(result.drives.value).toEqual(["C:\\", "D:\\"]);
    // In This-PC mode goUp is a no-op.
    await result.goUp();
    expect(result.computerMode.value).toBe(true);
  });

  it("goUp is a no-op at the POSIX root", async () => {
    mockApi((path) => dirResponse(path, []), "/");
    const result = useDirectoryBrowser();
    await result.goHome();
    expect(result.currentPath.value).toBe("/");
    expect(result.canGoUp.value).toBe(false);
    await result.goUp();
    expect(result.currentPath.value).toBe("/");
    expect(result.computerMode.value).toBe(false);
  });

  it("openComputer fetches the drive list and clears the folder view", async () => {
    mockApi((path) => dirResponse(path, []), "C:\\Users", [
      "C:\\",
      "D:\\",
      "E:\\",
    ]);
    const result = useDirectoryBrowser();
    await result.goHome();
    await result.openComputer();
    expect(result.computerMode.value).toBe(true);
    expect(result.drives.value).toEqual(["C:\\", "D:\\", "E:\\"]);
    expect(result.entries.value).toHaveLength(0);
  });

  it("isAtRoot detects POSIX root and Windows drive roots", () => {
    const result = useDirectoryBrowser();
    result.currentPath.value = "/";
    expect(result.isAtRoot.value).toBe(true);
    result.currentPath.value = "C:/";
    expect(result.isAtRoot.value).toBe(true);
    result.currentPath.value = "D:\\";
    expect(result.isAtRoot.value).toBe(true);
    result.currentPath.value = "/home";
    expect(result.isAtRoot.value).toBe(false);
  });

  it("builds Windows breadcrumbs with cumulative paths", async () => {
    mockApi((path) => dirResponse(path, []));
    const result = useDirectoryBrowser();
    await result.list("C:\\Users\\foo");
    const crumbs = result.breadcrumbs.value;
    expect(crumbs.map((c) => c.label)).toEqual(["C:\\", "Users", "foo"]);
    expect(crumbs[2].path).toBe("C:\\Users\\foo\\");
  });

  it("keeps a Windows network share intact when navigating up", async () => {
    mockApi((path) => dirResponse(path, []));
    const browser = useDirectoryBrowser();
    await browser.list("\\\\server\\share\\repo");
    expect(browser.breadcrumbs.value[0].path).toBe("\\\\server\\share\\");
    await browser.goUp();
    expect(browser.currentPath.value).toBe("\\\\server\\share\\");
    expect(parentOf(browser.currentPath.value)).toBeNull();
  });

  it("builds POSIX breadcrumbs root-first", async () => {
    mockApi((path) => dirResponse(path, []));
    const result = useDirectoryBrowser();
    await result.list("/home/foo");
    const crumbs = result.breadcrumbs.value;
    expect(crumbs.map((c) => c.label)).toEqual(["/", "home", "foo"]);
    expect(crumbs[0].path).toBe("/");
    expect(crumbs[2].path).toBe("/home/foo");
  });

  it("propagates a backend error reason", async () => {
    mockApi(() => ({
      data: { status: "error", message: "path_not_found" },
    }));
    const result = useDirectoryBrowser();
    await result.list("/x");
    expect(result.error.value).toBe("path_not_found");
    expect(result.entries.value).toHaveLength(0);
  });

  it("sets the truncated flag from the listing", async () => {
    mockApi(() =>
      dirResponse("/big", [dirEntry("a", "/big/a")], { truncated: true }),
    );
    const result = useDirectoryBrowser();
    await result.list("/big");
    expect(result.truncated.value).toBe(true);
  });

  it("enters the selected directory", async () => {
    mockApi((path) => dirResponse(path, [dirEntry("child", `${path}/child`)]));
    const result = useDirectoryBrowser();
    await result.list("/base");
    await result.list(result.entries.value[0].path);
    expect(result.currentPath.value).toBe("/base/child");
  });
});

describe("host picker lifecycle", () => {
  it("keeps Windows roots absolute and renders the POSIX root", () => {
    expect(parentOf("C:/file.txt")).toBe("C:/");
    expect(parentOf("C:/")).toBeNull();
    expect(buildBreadcrumbs("/")).toEqual([{ label: "/", path: "/" }]);
  });

  it("ignores a late folder result after switching to drives", async () => {
    let resolve!: (value: unknown) => void;
    getMock.mockImplementation(({ drives }) =>
      drives
        ? Promise.resolve({ data: { data: { drives: ["C:/", "G:/"] } } })
        : new Promise((done) => {
            resolve = done;
          }),
    );
    const browser = useDirectoryBrowser();
    const pending = browser.list("G:/slow");
    await browser.openComputer();
    resolve(dirResponse("G:/slow", []));
    await pending;
    expect(browser.computerMode.value).toBe(true);
    expect(browser.drives.value).toEqual(["C:/", "G:/"]);
  });

  it("does not apply home navigation after the picker closes", async () => {
    let resolve!: (value: unknown) => void;
    getMock.mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    const browser = useDirectoryBrowser();
    const pending = browser.goHome();
    browser.cancel();
    resolve(dirResponse("C:/Users/example", []));
    expect(browser.currentPath.value).toBe("");
    await pending;
    expect(getMock).toHaveBeenCalledTimes(1);
    expect(browser.loading.value).toBe(false);
  });
});
