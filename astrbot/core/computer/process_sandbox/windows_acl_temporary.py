"""Host-owned Windows ACL changes for a single restricted process tree."""

from __future__ import annotations

import ctypes
import stat
import struct
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import windows_acl_native as win
from .base import SandboxSpec
from .windows_acl import SandboxUnavailableError

_lock = threading.Lock()

_DACL = win.DACL_SECURITY_INFORMATION
_LABEL = win.LABEL_SECURITY_INFORMATION
_WRITE_OWNER = 0x80000
_INHERITED = 0x10
_open = win._bind(
    win.k32,
    "CreateFileW",
    win.HANDLE,
    win.LPCWSTR,
    win.DWORD,
    win.DWORD,
    win.LPVOID,
    win.DWORD,
    win.DWORD,
    win.HANDLE,
)
_drive_type = win._bind(win.k32, "GetDriveTypeW", win.DWORD, win.LPCWSTR)


@dataclass
class _RootChanges:
    """Shared changes on one pinned root, excluding per-execution capabilities."""

    label: bytes | None
    owner: bytes | None
    users: int = 0


_active: dict[Path, _RootChanges] = {}


def _security(path: Path) -> tuple[list[bytes], list[bytes]]:
    """Copy ACEs before releasing the Windows security descriptor.

    Args:
        path: Existing object to inspect.

    Returns:
        DACL entries and mandatory label entries in their original order.
    """
    dacl, label, descriptor = win.Sandbox._read_security(str(path), _DACL | _LABEL)
    try:
        if not dacl.value:
            raise SandboxUnavailableError(f"Missing DACL on {path}")
        entries: tuple[list[bytes], list[bytes]] = ([], [])
        for acl, target in zip((dacl, label), entries, strict=True):
            if acl.value:
                _, _, size, count, _ = struct.unpack("<BBHHH", ctypes.string_at(acl, 8))
                raw = ctypes.string_at(acl, size)
                offset = 8
                for _ in range(count):
                    length = struct.unpack_from("<H", raw, offset + 2)[0]
                    if length < 8 or offset + length > size:
                        raise SandboxUnavailableError(f"Invalid ACL on {path}")
                    target.append(raw[offset : offset + length])
                    offset += length
        return entries
    finally:
        win.LocalFree(descriptor)


def _set(path: Path, dacl: list[bytes], labels: list[bytes] | None = None) -> None:
    """Apply exact ACEs without merging same-trustee grants.

    Args:
        path: Pinned root directory.
        dacl: Current entries with the requested delta.
        labels: Mandatory labels, or None to leave labels untouched.
    """
    buffers = []
    for entries in (dacl, labels):
        if entries is None:
            buffers.append(None)
        else:
            data = b"".join(entries)
            buffers.append(
                ctypes.create_string_buffer(
                    struct.pack("<BBHHH", 2, 0, 8 + len(data), len(entries), 0) + data
                )
            )
    code = win.SetNamedSecurityInfoW(
        str(path),
        win.SE_FILE_OBJECT,
        _DACL | (_LABEL if labels is not None else 0),
        None,
        None,
        *buffers,
    )
    if code:
        raise win.Win32Error("SetNamedSecurityInfoW", code, str(path))


def _tree(root: Path):
    """Walk without silently skipping access errors or following junctions.

    Args:
        root: Directory approved by the caller.

    Yields:
        Each path and its security entries.
    """
    todo = [root]
    while todo:
        path = todo.pop()
        info = path.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or (
            stat.S_ISREG(info.st_mode) and info.st_nlink > 1
        ):
            raise SandboxUnavailableError(f"Cannot safely grant linked item: {path}")
        yield path, *_security(path)
        if stat.S_ISDIR(info.st_mode):
            todo.extend(path.iterdir())


@contextmanager
def temporary_access(spec: SandboxSpec, execution_id: str):
    """Grant a unique restricting SID, then remove only this execution's ACEs.

    Args:
        spec: Trusted launch policy, separate from the child arguments.
        execution_id: Per-launch absolute identifier shared with the trusted runner.

    Yields:
        Control while all approved directories have verified permissions.
    """
    identities = (
        dict(
            zip(
                spec.temporary_writable_roots,
                spec.temporary_root_identities,
                strict=True,
            )
        )
        if spec.temporary_root_identities
        else {}
    )
    roots: list[Path] = []
    standing = (spec.workspace, *spec.writable_roots) if spec.workspace_writable else ()
    try:
        for path in spec.temporary_writable_roots:
            if (
                not path.is_absolute()
                or not path.is_dir()
                or path.resolve(strict=True) != path
                or not path.name
                or _drive_type(path.anchor) != 3
            ):
                raise SandboxUnavailableError(
                    f"Expected an existing canonical local directory: {path}"
                )
            if any(path.is_relative_to(p.resolve(strict=True)) for p in standing):
                continue
            if any(p.resolve(strict=True).is_relative_to(path) for p in standing):
                raise SandboxUnavailableError(
                    f"Temporary grant contains a standing grant: {path}"
                )
            if not any(path.is_relative_to(p) for p in roots):
                roots = [p for p in roots if not p.is_relative_to(path)]
                roots.append(path)
    except OSError as exc:
        raise SandboxUnavailableError(f"Cannot resolve temporary grant: {exc}") from exc

    try:
        with ExitStack() as stack:
            native = win.Sandbox(str(spec.workspace), "read-only", None, [])
            stack.callback(native.close)
            sids = []
            for value in (
                win.temp_write_sid(execution_id),
                win.current_user_sid_string(),
                "S-1-16-4096",
                "S-1-1-0",
            ):
                ptr = native._parse_sid(value)
                sids.append(ctypes.string_at(ptr, win.GetLengthSid(ptr)))
            capability, user, low, world = sids
            grant = (
                struct.pack(
                    "<BBHI",
                    0,
                    3,
                    8 + len(capability),
                    win.GRANT_MASK & ~win.FILE_DELETE_CHILD,
                )
                + capability
            )
            owner = struct.pack("<BBHI", 0, 3, 8 + len(user), _WRITE_OWNER) + user
            label = struct.pack("<BBHI", 17, 3, 8 + len(low), 1) + low
            # Serialize Windows inheritance updates, never the process lifetimes.
            with _lock:
                for root in roots:
                    # No FILE_SHARE_DELETE: keep the root in place through cleanup.
                    handle = _open(str(root), 0x60000, 3, None, 3, 0x02200000, None)
                    if handle == win.HANDLE(-1).value:
                        raise win.Win32Error(
                            "CreateFileW", ctypes.get_last_error(), str(root)
                        )
                    stack.callback(win.CloseHandle, handle)
                    pinned = root.stat()
                    if root.resolve(strict=True) != root or (
                        identities
                        and (pinned.st_dev, pinned.st_ino) != identities[root]
                    ):
                        raise SandboxUnavailableError(f"Temporary root changed: {root}")
                    original, labels = _security(root)
                    for path, entries, existing in _tree(root):
                        if any(
                            ace[0] not in (0, 1)
                            or ace[8:] == capability
                            or (
                                ace[0] == 0
                                and (
                                    ace[8:] == world
                                    or ace[8:].startswith(
                                        bytes.fromhex("010300000000000505000000")
                                    )
                                )
                                and struct.unpack_from("<I", ace, 4)[0] & 0x500D0156
                            )
                            for ace in entries
                        ):
                            raise SandboxUnavailableError(f"Unsupported DACL on {path}")
                        if existing and (
                            len(existing) != 1
                            or existing[0][0] != 17
                            or existing[0][4:] != label[4:]
                        ):
                            raise SandboxUnavailableError(
                                f"Unsupported integrity label on {path}"
                            )
                        if not existing and labels:
                            raise SandboxUnavailableError(
                                f"Missing inherited integrity label on {path}"
                            )
                    changes = _active.get(root)
                    additions = [grant]
                    # Pin an explicit label on each nested root that depends on a
                    # temporary ancestor. Removing it restores inheritance if the
                    # ancestor outlives us. Leave existing explicit labels alone.
                    install_label = not labels or (
                        labels[0][1] & _INHERITED
                        and any(
                            parent in _active and _active[parent].label
                            for parent in root.parents
                        )
                    )
                    if changes is None:
                        changes = _RootChanges(
                            label if install_label else None,
                            owner if install_label and owner not in original else None,
                        )
                        if changes.owner:
                            additions.append(owner)
                    elif not labels or (changes.label and labels != [changes.label]):
                        raise SandboxUnavailableError(f"Active label changed on {root}")
                    index = next(
                        (i for i, a in enumerate(original) if a[1] & _INHERITED),
                        len(original),
                    )
                    updated = original[:index] + additions + original[index:]
                    if _security(root) != (original, labels):
                        raise SandboxUnavailableError(
                            f"Security changed during setup on {root}"
                        )
                    # A failed recursive update can already have changed the root.
                    _active[root] = changes
                    changes.users += 1
                    stack.callback(_release, root, grant)
                    _set(root, updated)
                    if changes.users == 1 and changes.label:
                        current, existing = _security(root)
                        if existing != labels or not all(
                            a in current for a in additions
                        ):
                            raise SandboxUnavailableError(
                                f"Security changed during setup on {root}"
                            )
                        _set(root, current, [label])
                        if _security(root)[1] != [label]:
                            raise SandboxUnavailableError(f"Cannot pin label on {root}")
                    for path, entries, existing in _tree(root):
                        if (
                            not any(
                                ace[0] == 0 and ace[8:] == capability for ace in entries
                            )
                            or not existing
                            or existing[0][4:] != label[4:]
                        ):
                            raise SandboxUnavailableError(
                                f"Temporary permissions did not propagate to {path}"
                            )
            yield
    except OSError as exc:
        raise SandboxUnavailableError(
            f"Temporary directory permission error: {exc}"
        ) from exc


def _release(root: Path, grant: bytes) -> None:
    """Remove this capability and the last user's shared changes.

    Args:
        root: Pinned directory.
        grant: Exact entry added for this execution.

    Raises:
        SandboxUnavailableError: Cleanup failed or a capability remains.
    """
    with _lock:
        changes = _active[root]
        changes.users -= 1
        if not changes.users:
            del _active[root]
        try:
            entries, existing = _security(root)
            dirty = grant in entries
            if dirty:
                entries.remove(grant)
            clear = None
            if not changes.users:
                if changes.owner is not None and changes.owner in entries:
                    entries.remove(changes.owner)
                    dirty = True
                if changes.label and existing == [changes.label]:
                    clear = []
            try:
                if dirty or clear is not None:
                    _set(root, entries, clear)
            except OSError:
                # A label error must not leave a temporary WRITE_OWNER or capability.
                if clear is not None:
                    _set(root, entries)
                raise
            for path, current, labels in _tree(root):
                if any(a[8:] == grant[8:] for a in current):
                    raise SandboxUnavailableError(
                        f"Temporary capability remains on {path}"
                    )
                if path == root and (
                    (not changes.users and changes.owner in current)
                    or (clear is not None and labels == [changes.label])
                ):
                    raise SandboxUnavailableError(
                        f"Temporary permissions remain on {path}"
                    )
                # An inherited entry can still be legitimate under another
                # grant or a user's explicit label. Verify its source.
                if path != root and not changes.users:
                    if (
                        clear is not None
                        and labels
                        and labels[0][1] & _INHERITED
                        and labels[0][4:] == changes.label[4:]
                        and not _security(path.parent)[1]
                    ):
                        raise SandboxUnavailableError(f"Orphaned label on {path}")
                    if (
                        changes.owner
                        and any(
                            a[1] & _INHERITED and a[4:] == changes.owner[4:]
                            for a in current
                        )
                        and not any(
                            a[1] & 3 and a[4:] == changes.owner[4:]
                            for a in _security(path.parent)[0]
                        )
                    ):
                        raise SandboxUnavailableError(f"Orphaned WRITE_OWNER on {path}")
        except Exception as exc:
            raise SandboxUnavailableError(
                f"Temporary ACL cleanup failed for {root}: {exc}"
            ) from exc
