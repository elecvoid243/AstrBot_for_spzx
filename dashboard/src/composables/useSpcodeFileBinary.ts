// Author: elecvoid243, 2026-07-22
// Spec: docs/superpowers/specs/2026-07-22-binary-preview-design.md §3
//
// Vue composable wrapping GET /spcode/file-binary.
//
// Endpoint contract (see tools/webapi/file_binary.py):
//   GET /spcode/file-binary?path=<rel>&[ref=<ref>][&worktree=<name>]
//   - scope=host: absolute current-disk file, no project/ref/worktree, no-store.
//   - Workspace path: serve file bytes from loaded project directory.
//   - Ref path: serve blob via `git show <ref>:<path>`.
//   - Whitelist: PDF/DOCX/XLSX/CSV/MD + images (PNG/JPG/GIF/WEBP/SVG/BMP/ICO);
//     other extensions → 415.
//   - ETag (weak) from mtime_ns + size; If-None-Match → 304.
//   - RFC 5987 Content-Disposition for unicode filenames.
//
// Response is RAW BYTES (no JSON envelope). We use axios `responseType:
// "blob"` so the browser keeps the bytes intact and downstream
// preview components can hand the Blob to pdfjs-dist / mammoth / xlsx /
// papaparse without re-encoding.
//
// Lifecycle: per-instance. Caller must invoke dispose() in
// onBeforeUnmount to prevent state writes after unmount and to abort
// any in-flight request.

import { ref, toValue, type MaybeRef } from "vue";
import { workspaceFileApi } from "@/api/v1";
import { useSpcodeSession } from "@/composables/useSpcodeSession";

export interface FileBinaryData {
  /** Decoded Blob carrying the file bytes (mime from server). */
  blob: Blob;
  /** Requested path; host mode uses an absolute path. */
  path: string;
  /** Git ref used, or "" for workspace path. */
  ref: string;
  /** Resolved sha (git mode), or "" for workspace path. */
  resolvedSha: string;
  /** Whitelist kind: pdf | docx | xlsx | csv | md | image. */
  kind: FileBinaryKind;
  /** Declared file size in bytes. */
  size: number;
  /** Suggested filename from Content-Disposition (already RFC 5987-decoded). */
  filename: string;
  /** Raw ETag string from the response header. */
  etag: string;
}

export type FileBinaryKind = "pdf" | "docx" | "xlsx" | "csv" | "md" | "image";

export type FileBinaryState =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "ok"; data: FileBinaryData; notModified?: boolean }
  | { kind: "error"; reason: string };

export interface UseSpcodeFileBinary {
  /** Fetch current bytes for (path, ref). Legacy reads revalidate with an
   *  ETag; host reads always request current disk contents without caching. */
  fetchBinary(path: string, ref: string): Promise<void>;
  /** Cached snapshot for (path, ref), or null when never fetched. */
  getData(path: string, ref: string): FileBinaryData | null;
  /** State for (path, ref). */
  getState(path: string, ref: string): FileBinaryState;
  /** True while a request for (path, ref) is in flight. */
  isLoading(path: string, ref: string): boolean;
  /** Drop every cached entry. Call when switching projects. */
  invalidateAll(): void;
  /** Tear down. Cancels any in-flight request and clears caches. */
  dispose(): void;
}

function cacheKey(path: string, ref: string): string {
  return `${path}\0${ref}`;
}

function etagKey(parts: {
  umo: string | null;
  worktree: string | null;
  path: string;
  ref: string;
}): string {
  return [parts.umo ?? "", parts.worktree ?? "", parts.path, parts.ref].join(
    "\0",
  );
}

// Image extensions (spec 2026-07-31). Must stay in sync with the backend
// MIME_BY_EXT whitelist in tools/webapi/_helpers.py.
const IMAGE_EXTS = [
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".webp",
  ".svg",
  ".bmp",
  ".ico",
];

function detectKind(filename: string): FileBinaryKind | null {
  const lower = filename.toLowerCase();
  if (lower.endsWith(".pdf")) return "pdf";
  if (lower.endsWith(".docx")) return "docx";
  if (lower.endsWith(".xlsx")) return "xlsx";
  if (lower.endsWith(".csv")) return "csv";
  if (lower.endsWith(".md")) return "md";
  if (IMAGE_EXTS.some((ext) => lower.endsWith(ext))) return "image";
  return null;
}

/** RFC 5987 / RFC 6266 `Content-Disposition` filename decoder.
 *  Handles `filename=` (legacy) and `filename*=UTF-8''<percent-encoded>`
 *  (RFC 5987). Returns the fallback `defaultName` when the header is
 *  absent or unparseable. */
export function parseContentDisposition(
  header: string | null | undefined,
  defaultName: string,
): string {
  if (!header) return defaultName;
  const starMatch = /filename\*\s*=\s*([^';]*)'([^']*)'([^;]+)/i.exec(header);
  if (starMatch) {
    try {
      const decoded = decodeURIComponent(starMatch[3]);
      if (decoded) return decoded;
    } catch {
      // fall through to legacy filename=
    }
  }
  const legacyMatch = /filename\s*=\s*("([^"]*)"|([^;]+))/i.exec(header);
  if (legacyMatch) {
    const raw = legacyMatch[2] ?? legacyMatch[3] ?? "";
    return raw.trim();
  }
  return defaultName;
}

/** Trim surrounding whitespace from a header value. */
function normalizeHeader(raw: string | undefined): string {
  return raw ? raw.trim() : "";
}

/** Classify an axios error into a reason code for the UI. */
function classifyError(err: unknown): string {
  if (typeof err === "object" && err !== null) {
    const anyErr = err as { code?: string; message?: string };
    if (
      anyErr.code === "ERR_NETWORK" ||
      /network/i.test(anyErr.message ?? "")
    ) {
      return "network";
    }
    const resp = (anyErr as { response?: { status?: number } }).response;
    const status = resp?.status;
    if (status === 403) return "permission_denied";
    if (status === 304) return "not_modified";
    if (status === 404) return "not_found";
    if (status === 415) return "unsupported_type";
    if (status === 413) return "too_large";
    if (status && status >= 400 && status < 500) return "client_error";
    if (status && status >= 500) return "server_error";
  }
  return "unknown";
}

export function useSpcodeFileBinary(
  worktreeRef: MaybeRef<string | null> = null,
  hostRead: MaybeRef<boolean> = false,
): UseSpcodeFileBinary {
  const session = useSpcodeSession();
  const dataMap = ref<Map<string, FileBinaryData>>(new Map());
  const stateMap = ref<Map<string, FileBinaryState>>(new Map());
  const etagMap = new Map<string, string>();
  const inflight = new Map<string, AbortController>();
  let isMounted = true;

  function setState(key: string, next: FileBinaryState): void {
    const m = new Map(stateMap.value);
    m.set(key, next);
    stateMap.value = m;
  }
  function setData(key: string, next: FileBinaryData): void {
    const m = new Map(dataMap.value);
    m.set(key, next);
    dataMap.value = m;
  }

  async function fetchBinary(path: string, ref: string): Promise<void> {
    if (!isMounted) return;
    if (!path) return;
    const key = cacheKey(path, ref);

    const umo = session.umo.value;
    const host = toValue(hostRead);
    if (!umo && !host) {
      setState(key, { kind: "error", reason: "no_project_loaded" });
      return;
    }

    inflight.get(key)?.abort();
    const ctrl = new AbortController();
    inflight.set(key, ctrl);
    setState(key, { kind: "loading" });

    const worktree = toValue(worktreeRef);
    const ek = etagKey({ umo, worktree, path, ref });
    const etag = host ? undefined : etagMap.get(ek);

    try {
      const resp = await workspaceFileApi.get<unknown>("chat/file-binary", {
        params: {
          path,
          ...(umo ? { umo } : {}),
          ...(host
            ? { scope: "host" }
            : {
                ...(worktree ? { worktree } : {}),
                ...(ref ? { ref } : {}),
              }),
        },
        headers: etag ? { "If-None-Match": etag } : {},
        // The endpoint returns RAW BYTES (no JSON envelope). 304 must
        // pass validateStatus so we can mark notModified.
        validateStatus: (s) => (s >= 200 && s < 300) || s === 304,
        responseType: "blob",
        signal: ctrl.signal,
      });
      if (!isMounted || inflight.get(key) !== ctrl) return;

      if (resp.status === 304) {
        const prev = dataMap.value.get(key);
        if (prev) {
          setState(key, { kind: "ok", data: prev, notModified: true });
        } else {
          setState(key, { kind: "error", reason: "not_modified" });
        }
        return;
      }

      const blob = (resp.data as unknown as Blob | undefined) ?? new Blob();
      const headers = (resp.headers ?? {}) as Record<string, string>;
      const contentType =
        headers["content-type"] ?? blob.type ?? "application/octet-stream";
      if (contentType.includes("application/json")) {
        const envelope = JSON.parse(await blob.text());
        if (!isMounted || inflight.get(key) !== ctrl) return;
        setState(key, {
          kind: "error",
          reason: envelope.reason ?? envelope.data?.reason ?? "server_error",
        });
        return;
      }
      // Browsers sometimes drop blob.type when constructed from raw
      // bytes — re-create the blob with the declared mime so
      // downstream consumers can rely on blob.type.
      const typedBlob = blob.type
        ? blob
        : new Blob([blob], { type: contentType });

      const newEtag = normalizeHeader(headers.etag ?? headers.ETag);
      if (newEtag) etagMap.set(ek, newEtag);

      const fallbackName = path.split(/[\\/]/).pop() || "download";
      const cdHeader =
        headers["content-disposition"] ?? headers["Content-Disposition"];
      const filename = parseContentDisposition(cdHeader, fallbackName);
      const kind = detectKind(filename);
      if (!kind) {
        // Defence-in-depth: backend already enforces 415 on whitelist
        // violations, but we still fail closed if the response is
        // somehow non-whitelisted.
        setState(key, { kind: "error", reason: "unsupported_type" });
        return;
      }

      const resolvedShaHeader = normalizeHeader(
        headers["x-resolved-sha"] ?? headers["X-Resolved-Sha"],
      );
      const snap: FileBinaryData = {
        blob: typedBlob,
        path,
        ref,
        resolvedSha: resolvedShaHeader,
        kind,
        size: typedBlob.size,
        filename,
        etag: newEtag,
      };
      setData(key, snap);
      setState(key, { kind: "ok", data: snap, notModified: false });
    } catch (err) {
      if (!isMounted || inflight.get(key) !== ctrl) return;
      if ((err as { name?: string })?.name === "CanceledError") return;
      setState(key, { kind: "error", reason: classifyError(err) });
    } finally {
      if (inflight.get(key) === ctrl) inflight.delete(key);
    }
  }

  function getData(path: string, ref: string): FileBinaryData | null {
    return dataMap.value.get(cacheKey(path, ref)) ?? null;
  }
  function getState(path: string, ref: string): FileBinaryState {
    return stateMap.value.get(cacheKey(path, ref)) ?? { kind: "idle" };
  }
  function isLoading(path: string, ref: string): boolean {
    return getState(path, ref).kind === "loading";
  }
  function invalidateAll(): void {
    for (const ctrl of inflight.values()) ctrl.abort();
    inflight.clear();
    stateMap.value = new Map();
    dataMap.value = new Map();
    etagMap.clear();
  }

  function dispose(): void {
    isMounted = false;
    for (const ctrl of inflight.values()) ctrl.abort();
    inflight.clear();
    etagMap.clear();
    stateMap.value = new Map();
    dataMap.value = new Map();
  }

  return {
    fetchBinary,
    getData,
    getState,
    isLoading,
    invalidateAll,
    dispose,
  };
}
