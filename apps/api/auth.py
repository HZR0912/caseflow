"""从服务端配置解析身份；客户端仅持有不透明凭据。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from collections.abc import Mapping
from typing import Annotated

from core.policy.opa_client import PolicySubject
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from apps.api.settings import Settings, get_settings

bearer = HTTPBearer(auto_error=False)
logger = logging.getLogger("caseflow.auth")
_DIRECTORY_QUERY = "SELECT active,department_id FROM org_members WHERE tenant=%s AND id=%s"


def subject_from_credential(identity) -> PolicySubject:
    return PolicySubject(
        id=identity.user_id,
        role=identity.role,
        tenant=identity.tenant,
        roles=tuple(identity.roles),
        department_id=identity.department_id,
        managed_departments=tuple(identity.managed_departments),
        capabilities=tuple(identity.capabilities),
        approval_limit_cents=identity.approval_limit_cents,
        active=identity.active,
    )


async def get_current_subject(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    settings: Annotated[Settings, Depends(get_settings)],
    request: Request,
) -> PolicySubject:
    if credentials is not None:
        digest = hashlib.sha256(credentials.credentials.encode("utf-8")).hexdigest()
        for identity in settings.auth_credentials:
            if secrets.compare_digest(digest, identity.token_sha256):
                if not identity.active:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="subject_inactive",
                    )
                subject = subject_from_credential(identity)
                return await check_directory_subject(request, subject)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid_or_missing_credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _classify_directory_error(exc: Exception) -> str:
    from psycopg import OperationalError
    from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

    if isinstance(exc, PoolTimeout):
        return "pool_timeout"
    if isinstance(exc, TooManyRequests):
        return "pool_exhausted"
    if isinstance(exc, PoolClosed):
        return "pool_closed"
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate in {"42P01", "42703", "3F000"}:
        return "directory_schema_unavailable"
    if isinstance(exc, OperationalError) or (sqlstate or "").startswith("08"):
        return "database_connection_unavailable"
    return "database_error"


def _apply_directory_row(subject: PolicySubject, row) -> PolicySubject:
    if not row:
        return subject
    if isinstance(row, Mapping):
        active = row["active"]
        department_id = row["department_id"]
    else:
        active = row[0]
        department_id = row[1]
    if not active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="subject_inactive")
    # Credentials identify the actor and its explicit capabilities. Current
    # employment department is a versioned directory fact, including after
    # a completed transfer; an old credential cannot pin the old department.
    return subject.model_copy(update={"department_id": department_id})


async def check_directory_subject(request, subject):
    import psycopg
    from psycopg_pool import PoolClosed

    approvals = getattr(request.app.state, "approvals", None)
    supplier = getattr(request.app.state, "mockcorp", None)
    params = (subject.tenant, subject.id)

    try:
        if approvals is not None:
            pool = getattr(approvals, "pool", None)
            if pool is not None and getattr(pool, "closed", False):
                raise PoolClosed("approvals pool is closed")
            if callable(getattr(approvals, "connection", None)):
                async with approvals.connection() as conn:
                    cursor = await conn.execute(_DIRECTORY_QUERY, params)
                    row = await cursor.fetchone()
                return _apply_directory_row(subject, row)
            if pool is not None:
                raise psycopg.OperationalError("approvals pool connection interface unavailable")

            def check_approvals_fallback():
                with psycopg.connect(approvals.url, connect_timeout=5) as conn:
                    return conn.execute(_DIRECTORY_QUERY, params).fetchone()

            row = await asyncio.to_thread(check_approvals_fallback)
            return _apply_directory_row(subject, row)

        if supplier is not None and hasattr(supplier.store, "_connect"):

            def check_supplier():
                with supplier.store._connect() as conn:
                    return conn.execute(_DIRECTORY_QUERY, params).fetchone()

            row = await asyncio.to_thread(check_supplier)
            return _apply_directory_row(subject, row)

        return subject
    except psycopg.Error as exc:
        category = _classify_directory_error(exc)
        logger.warning(
            "identity_directory_read_failed category=%s cause=%s sqlstate=%s",
            category,
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="identity_directory_unavailable",
        ) from exc


SubjectDep = Annotated[PolicySubject, Depends(get_current_subject)]
