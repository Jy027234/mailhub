"""Search the current account's existing local workspace, without network access."""

from email.parser import BytesHeaderParser
from email.policy import default
from local_host.mail_index import mail_key
from local_host.screening_store import cache_identity
from local_host.screening_mail import _parsed_cache_key, _cached_raw, _raw_cache_key


def search_local(chat, query):
    q = query.strip().casefold()
    if not q:
        return []
    items = []
    for item in chat.conversations.list(q)[:8]:
        items.append(dict(kind="对话", title=item["title"], id=item["id"]))
    if chat.mail:
        for record in chat.mail.outbox.list():
            if any(
                q in str(record.get(k, "")).casefold()
                for k in ("subject", "body_text", "to")
            ):
                items.append(
                    dict(
                        kind="发件",
                        title=record["subject"] or "无主题",
                        id=record["id"],
                    )
                )
                if len(items) >= 16:
                    break
    account = chat.service.store.config("account")
    mailbox_ids = set()
    if account and chat.mailbox:
        for row in chat.mailbox.local_matches(account, q)[:30]:
            match = row.get("match", "")
            kind = (
                "附件"
                if match.startswith("附件")
                else "联系人"
                if match == "联系人"
                else "邮件"
            )
            mailbox_ids.add(row["id"])
            items.append(
                dict(
                    origin="mailbox",
                    kind=kind,
                    title=row["subject"] or "无主题",
                    id=row["id"],
                    detail=" · ".join(
                        v
                        for v in (
                            match.removeprefix("附件 · "),
                            row["name"] or row["address"],
                            row["date"][:10],
                        )
                        if v
                    ),
                )
            )
    if not chat.projects:
        return items
    tracker = chat.projects.tracker
    account, state = tracker.current()
    if not account:
        return items
    address = cache_identity(account)
    groups = state.get("report", {}).get("groups", [])
    for g in groups:
        if (
            q
            in " ".join(
                [
                    g["name"],
                    g["summary"],
                    g["status"],
                    *(t["text"] for t in g.get("tasks", [])),
                ]
            ).casefold()
        ):
            items.append(dict(kind="项目", title=g["name"], id=g["id"]))
    sources = [(g["name"], s) for g in groups for s in g["sources"]]
    for name, s in sorted(sources, key=lambda row: row[1]["at"], reverse=True):
        ref = state["sources"].get(s["id"])
        if not ref or ref["folder"] not in {
            f["folder_ref"] for f in account["folders"]
        }:
            continue
        if (
            mail_key(account, (ref["folder"], ref["validity"], ref["uid"]))
            in mailbox_ids
        ):
            continue
        data = tracker.data.cached(_parsed_cache_key(address, **ref)) or {}
        title = s["subject"] or "无主题"
        kind = "邮件"
        hit = q in title.casefold() or q in str(data.get("body_text", "")).casefold()
        for a in data.get("attachments", []):
            if q in (str(a.get("name", "")) + " " + str(a.get("text", ""))).casefold():
                title = str(a.get("name") or "附件") + " · " + title
                hit = True
                kind = "附件"
                break
        if not hit:
            raw = _cached_raw(chat.service, _raw_cache_key(address, **ref))
            if raw:
                head = BytesHeaderParser(policy=default).parsebytes(
                    raw.split(b"\r\n\r\n", 1)[0][:65536]
                )
                hit = any(
                    q in str(v).casefold()
                    for field in ("from", "to", "cc")
                    for v in head.get_all(field, [])
                )
                kind = "联系人"
        if hit:
            items.append(
                dict(
                    kind=kind,
                    title=title,
                    id=s["id"],
                    detail=name + " · " + s["at"][:10],
                )
            )
            if len(items) >= 60:
                break
    return items
