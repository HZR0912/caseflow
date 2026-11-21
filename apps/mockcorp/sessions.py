"""Verify MockCorp's explicitly registered sessions against current identity state."""

from datetime import UTC, datetime

from core.graph.contracts import StrictModel
from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from apps.api.auth import SubjectDep

router = APIRouter()


class SessionCheck(StrictModel):
    account_id: str = Field(min_length=1, max_length=100)
    session_id: str = Field(min_length=1, max_length=100)


@router.post("/v1/identity/sessions/verify")
def verify_session(body: SessionCheck, subject: SubjectDep, request: Request):
    store = request.app.state.mockcorp.store
    if not hasattr(store, "_connect"):
        raise HTTPException(503, "persistent_session_store_required")
    with store._connect() as conn:
        row = conn.execute(
            "SELECT a.data,m.state->'users'->a.identity_user_id FROM mockcorp_accounts a "
            "JOIN mockcorp_state m ON m.tenant=a.tenant WHERE a.tenant=%s "
            "AND a.system='identity' AND a.external_id=%s "
            "AND (SELECT count(*) FROM asset_account_links l WHERE l.tenant=a.tenant "
            "AND l.system=a.system AND l.external_id=a.external_id AND l.status!='retired')=1 "
            "AND EXISTS(SELECT 1 FROM asset_account_links l WHERE l.tenant=a.tenant "
            "AND l.system=a.system AND l.external_id=a.external_id AND l.person_id=%s "
            "AND l.status='confirmed')",
            (subject.tenant, body.account_id, subject.id),
        ).fetchone()
        if not row or not row[1] or not row[1]["active"]:
            raise HTTPException(403, "mockcorp_session_denied")
        session = next((s for s in row[0]["sessions"] if s["id"] == body.session_id), None)
        if not session or session["status"] != "active":
            raise HTTPException(403, "mockcorp_session_denied")
        if session["expires_at"] and datetime.fromisoformat(session["expires_at"]) <= datetime.now(
            UTC
        ):
            raise HTTPException(403, "mockcorp_session_denied")
        return {"authenticated": True, "issuer": "mockcorp", "account_id": body.account_id}
