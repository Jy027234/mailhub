"""Proposal identity within an authorized delivery group."""

from dataclasses import replace

from mailhub.domain import CandidateType, MailActionCandidate, MailMessageProjection


def new_source_proposals(
    message: MailMessageProjection,
    subject_id: str,
    proposals: tuple[MailActionCandidate, ...],
    existing: tuple[MailActionCandidate, ...],
) -> tuple[MailActionCandidate, ...]:
    """Called under the repository's source lock, including historical decisions.

    Each proposal type belongs to the first copy that produced it. Re-analysis
    of that same delivery can still create a new revision for changed output.
    """
    ids = {item.candidate_id for item in existing}
    revisions: dict[CandidateType, int] = {}
    other_copies: set[CandidateType] = set()
    for item in existing:
        if item.message_id != message.message_id:
            other_copies.add(item.candidate_type)
        else:
            revisions[item.candidate_type] = max(
                revisions.get(item.candidate_type, 0), item.revision
            )
    result: list[MailActionCandidate] = []
    for item in proposals:
        if (item.tenant_id, item.subject_id, item.message_id) != (
            message.tenant_id,
            subject_id,
            message.message_id,
        ):
            raise ValueError("candidate_source_mismatch")
        if item.candidate_id in ids or item.candidate_type in other_copies:
            continue
        revision = revisions.get(item.candidate_type, 0) + 1
        revisions[item.candidate_type] = revision
        ids.add(item.candidate_id)
        result.append(replace(item, revision=revision))
    return tuple(result)
