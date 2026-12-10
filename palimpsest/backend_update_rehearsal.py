"""Internal orchestration for disposable scheduled-cutover rehearsals.

No autonomous launcher or apply endpoint is wired to this module. Callers must
own and drain every process in the fixture, hold the canonical authority fence,
provide canonically verified runtimes, and launch only against isolated copies.
"""
from __future__ import annotations

from palimpsest.backend_update_journal import CutoverJournal, JournalError, _epoch


class ProbeRejected(RuntimeError):
    """Protocol did not verify, and the launched fixture process has been reaped."""


def rehearse_cold_start(root, *, now, quiesced_source, probe, verified_digests=None):
    """Select, verify and reap a disposable runtime from durable schedule state.

    ``quiesced_source`` is the supervisor's held fence context. A probe receives
    (release digest, checkpoint name, fenced source) and must start on a verified
    isolated copy, not the source, and confirm the authenticated protocol and
    exact expected data and prove the fixture process reaped before returning
    ``True``. Only explicit, reaped probe refusal
    permits immediate rollback. Other failures leave pending intent for a new
    startup *after* the owner proves cleanup; never start a second process when
    the preceding namespace is uncertain.
    """
    if not _epoch(now):
        raise JournalError("invalid rehearsal clock")
    with CutoverJournal.open(root) as journal, quiesced_source as source:
        def verify(release, checkpoint):
            if probe(release, checkpoint, source) is not True:
                raise JournalError("rehearsal probe did not report a verified and reaped runtime")

        def rollback():
            journal.begin_rollback()
            previous = journal.state()["active"]
            verify(previous, "rollback")
            journal.finish_rollback()
            return {"status": "rolled_back", "active": previous}

        state = journal.state()
        required = {state[key] for key in ("active", "previous", "candidate")} - {None}
        if verified_digests is not None and not required <= verified_digests:
            raise JournalError("scheduled and rollback releases must both be canonically verified")
        if state["phase"] in ("switched", "rolling_back"):
            return rollback()
        if state["phase"] == "idle" or now < state["not_before"]:
            verify(state["active"], "startup")
            return {"status": "started", "active": state["active"]}
        verify(state["candidate"], "pre_switch")
        if not journal.switch(now=now):
            raise RuntimeError("due schedule did not select the candidate")
        selected = journal.state()["active"]
        try:
            verify(selected, "post_switch")
        except ProbeRejected:
            return rollback()
        journal.commit()
        return {"status": "updated", "active": selected}
