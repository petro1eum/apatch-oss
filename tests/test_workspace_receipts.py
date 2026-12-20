"""A sandbox may allow the checkout but deny the default per-user store."""
import errno
import os
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from apatch import contribution as C
from apatch import governed_work as G
from apatch import trust_identity
from apatch import workspace_receipts as WR

pytestmark = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd, reason="POSIX workspace-write sandbox"
)


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.delenv("APATCH_CONTRIB_STORE", raising=False)
    default = tmp_path / "home" / "contributions"
    monkeypatch.setattr(C, "contribution_store_dir", lambda: str(default))
    monkeypatch.setattr("apatch.timesheet.contribution_store_dir", lambda: str(default))
    workspace = tmp_path / "checkout"
    folder = workspace / ".apatch" / "governed_work"
    folder.mkdir(parents=True)
    key = Ed25519PrivateKey.generate()
    provider = SimpleNamespace(sign=key.sign, get_public_key=key.public_key().public_bytes_raw)
    ident = SimpleNamespace(key_provider=provider, agent_id="qa", cert_path=None)
    monkeypatch.setattr(trust_identity, "load_local_identity", lambda *_: ident)
    binding = {"binding_id": "tcpsb_" + "b" * 32}
    session = {
        "session_id": "apatch_sess_1",
        "started_at": "2026-12-20T08:00:00Z",
        "artifacts": [{"kind": "project-source-binding", "id": binding["binding_id"],
                       "content_hash": G.document_hash(binding)}],
    }
    rows = [{"id": "op_0001", "timestamp": "2026-12-20T08:00:01Z",
             "payload": {"governed_session_id": session["session_id"], "files": ["result.json"]}}]
    monkeypatch.setattr(C, "_ledger_rows_for_session", lambda *_: rows)
    return SimpleNamespace(
        root=str(workspace), directory=folder / "contributions", session=session, provider=provider,
        read=lambda **kw: G._load_source_bound_contributions(
            str(workspace), session_ids={session["session_id"]}, binding=binding,
            key_provider=provider, **kw),
    )


def deny(*args):
    raise PermissionError(errno.EPERM, "home denied")


def test_normal_store_unchanged(case):
    event = C.emit_contribution(case.root, case.session)
    assert case.read() == [event]
    assert not case.directory.exists()


def test_denied_home_signed_local_replay_and_scope(case, monkeypatch):
    monkeypatch.setattr(C, "_persist_event", deny)
    event = C.emit_contribution(case.root, case.session)
    assert C.verify_event(event, case.provider.get_public_key())
    assert C.emit_contribution(case.root, case.session) == event
    assert case.read() == [event]
    receipt, = case.directory.iterdir()
    assert receipt.stat().st_mode & 0o077 == 0
    assert case.directory.stat().st_mode & 0o077 == 0
    with pytest.raises(G.GovernedWorkError, match="missing ContributionEvents"):
        case.read(store_dir=str(case.directory.parent / "other"))
    with pytest.raises(ValueError, match="signature or session"):
        WR.load(case.root, case.session["session_id"], Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    receipt.write_text(receipt.read_text().replace("op_0001", "op_0002"))
    with pytest.raises(G.GovernedWorkError, match="invalid workspace"):
        case.read()
    with pytest.raises(ValueError):
        C.emit_contribution(case.root, case.session)


def test_no_fallback_for_unbound_explicit_or_storage_errors(case, monkeypatch):
    monkeypatch.setattr(C, "_persist_event", deny)
    with pytest.raises(PermissionError):
        C.emit_contribution(case.root, dict(case.session, artifacts=[]))
    with pytest.raises(PermissionError):
        C.emit_contribution(case.root, case.session, store_dir="/configured")
    with monkeypatch.context() as m:
        m.setenv("APATCH_CONTRIB_STORE", "/configured")
        with pytest.raises(PermissionError):
            C.emit_contribution(case.root, case.session)

    def full(*args):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(C, "_persist_event", full)
    with pytest.raises(OSError, match="disk full"):
        C.emit_contribution(case.root, case.session)
    assert not case.directory.exists()


def test_no_symlink_traversal(case, tmp_path, monkeypatch):
    monkeypatch.setattr(C, "_persist_event", deny)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    case.directory.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        C.emit_contribution(case.root, case.session)
    with pytest.raises(G.GovernedWorkError):
        case.read()
    assert not list(outside.iterdir())


def test_attest_produces_readable_session_evidence_without_manual_recovery(case, monkeypatch):
    from apatch.runtime.runtime import MutationRuntime
    from apatch.runtime.session import start_session
    from apatch.session_state import (
        PHASE_COMPLETE,
        load_session_state,
        save_session_state,
    )

    monkeypatch.setattr(C, "_persist_event", deny)
    chain = SimpleNamespace(
        has_trustchain=lambda: True, iter_ledger_entries=lambda: iter(()),
        commit_action=lambda action, _: action == "apatch_attest",
    )
    monkeypatch.setattr("apatch.trustchain_helper.TrustChainHelper", lambda *_a, **_kw: chain)
    monkeypatch.setattr("apatch.avatar_delivery.sync_avatar_state", lambda *_: {"ok": True})
    start_session(case.root, "Deliver the assigned report")
    session = load_session_state(case.root)
    session.update(phase=PHASE_COMPLETE, artifacts=case.session["artifacts"])
    case.session["session_id"] = session["session_id"]
    save_session_state(case.root, session)
    result = MutationRuntime(case.root).attest()
    assert result["ok"] and result["contribution_receipt"]["status"] == "emitted"
    event, = case.read()
    assert event["event_id"] == result["contribution_receipt"]["event_id"]
    reference, = G._source_bound_session_refs([event])
    assert reference["governed_session_id"] == session["session_id"]
    assert reference["started_at"] and reference["ended_at"]
