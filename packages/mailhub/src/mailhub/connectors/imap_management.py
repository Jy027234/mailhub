"""Explicit user actions only. Inventory and background readers never call this module."""

from __future__ import annotations

import imaplib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from mailhub.connectors.imap_inventory import (
    ImapInventoryError,
    _folder_ref,
    _logout,
    _response_integer,
    _select_readonly,
    connect_imap,
)

_FLAGS = {
    "read": ("+FLAGS.SILENT", r"(\Seen)"),
    "unread": ("-FLAGS.SILENT", r"(\Seen)"),
    "star": ("+FLAGS.SILENT", r"(\Flagged)"),
    "unstar": ("-FLAGS.SILENT", r"(\Flagged)"),
}


@dataclass(frozen=True)
class Selection:
    folder: str
    validity: str
    uids: Sequence[int]

    def sequence(self) -> str:
        if (
            not 1 <= len(self.uids) <= 500
            or len(set(self.uids)) != len(self.uids)
            or any(type(uid) is not int or not 1 <= uid < 2**32 for uid in self.uids)
        ):
            raise ValueError("imap_selection_invalid")
        return ",".join(str(uid) for uid in self.uids)


def _can_move(client: imaplib.IMAP4_SSL) -> bool:
    status, data = client.capability()
    names = {word.upper() for line in data if isinstance(line, bytes) for word in line.split()}
    return status == "OK" and b"MOVE" in names


def _flags(client: imaplib.IMAP4_SSL, selected: Selection) -> dict[int, dict[str, bool]]:
    status, data = client.uid("FETCH", selected.sequence(), "(UID FLAGS)")
    found: dict[int, dict[str, bool]] = {}
    for line in data or []:
        if not isinstance(line, bytes):
            continue
        uid = re.search(rb"\bUID\s+(\d+)\b", line, re.I)
        flags = re.search(rb"\bFLAGS\s+\(([^)]*)\)", line, re.I)
        if uid and flags and int(uid[1]) in selected.uids:
            values = flags[1].lower().split()
            found[int(uid[1])] = {"read": b"\\seen" in values, "star": b"\\flagged" in values}
    if status != "OK" or set(found) != set(selected.uids):
        raise ImapInventoryError("imap_selection_changed")
    return found


def inspect_selection(
    host: str, port: int, auth: Mapping[str, str], selected: Selection
) -> tuple[dict[int, dict[str, bool]], bool]:
    client = connect_imap(host, port, auth, 20)
    try:
        _select_readonly(client, _folder_ref(selected.folder), selected.validity)
        return _flags(client, selected), _can_move(client)
    finally:
        _logout(client)


def apply_selection(
    host: str,
    port: int,
    auth: Mapping[str, str],
    selected: Selection,
    action: str,
    destination: tuple[str, str] | None,
    authorize: Callable[[], None],
) -> bool:
    """Execute one command, never retry, and require evidence before reporting success."""
    sequence = selected.sequence()
    source = _folder_ref(selected.folder)
    if action == "move":
        if not destination or destination[0] == source or len(selected.uids) != 1:
            raise ValueError("imap_destination_invalid")
    elif action not in _FLAGS or destination:
        raise ValueError("imap_action_invalid")
    client = connect_imap(host, port, auth, 20)
    try:
        if destination:
            target = _folder_ref(destination[0])
            if not _can_move(client):
                raise ImapInventoryError("imap_move_unsupported")
            _select_readonly(client, target, destination[1])
        status, _ = client.select(source, readonly=False)
        validity = _response_integer(client, "UIDVALIDITY")
        if status != "OK" or not validity or str(validity) != selected.validity:
            raise ImapInventoryError("imap_selection_changed")
        _flags(client, selected)
        authorize()
        if destination:
            status, _ = client.uid("MOVE", sequence, target)
            _, evidence = client.response("COPYUID")
            return status == "OK" and any(
                isinstance(line, bytes)
                and re.fullmatch(rb"(\d+) (\d+) ([1-9]\d*)", line)
                and line.split()[:2] == [destination[1].encode(), sequence.encode()]
                for line in evidence or []
            )
        status, _ = client.uid("STORE", sequence, *_FLAGS[action])
        key = "read" if action in {"read", "unread"} else "star"
        desired = action in {"read", "star"}
        return status == "OK" and all(
            flags[key] == desired for flags in _flags(client, selected).values()
        )
    finally:
        # CLOSE can expunge unrelated messages marked \Deleted by another client.
        _logout(client)
