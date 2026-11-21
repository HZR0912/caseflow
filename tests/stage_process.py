"""Isolated P2 process-loss probe; uses real API, OPA, DB and supplier domain."""

import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import httpx
from apps.api.auth import subject_from_credential
from apps.api.main import app as source_app
from apps.api.settings import Settings, get_settings
from apps.mockcorp.main import create_app
from apps.mockcorp.models import MockSettings
from apps.mockcorp.store import PostgresStore
from core.graph.approval_service import ApprovalService
from core.jobs.service import BackgroundJobs
from core.obs.runtime import Runtime
from core.policy.opa_client import PolicyClient
from core.tools.execution import RetryPolicy
from core.tools.payload import PlanCipher
from fastapi import FastAPI


async def main():
    import apps.mockcorp.main as provider_api

    assert "/caseflow_verify_" in os.environ["DATABASE_URL"]
    settings = Settings(
        _env_file=None,
        database_url=os.environ["DATABASE_URL"],
        **json.loads(os.environ["CASEFLOW_STAGE_SETTINGS"]),
    )
    row = json.loads(os.environ["CASEFLOW_STAGE_ROW"])
    mode, marker = sys.argv[1:3]
    policy = PolicyClient(settings.opa_url)
    service = ApprovalService(
        settings.database_url,
        policy,
        cipher=PlanCipher(settings.execution_encryption_key.get_secret_value()),
        approvers_provider=lambda: [
            subject_from_credential(item).model_dump(mode="json")
            for item in settings.auth_credentials
        ],
    )
    config = MockSettings(
        _env_file=None,
        provider_grant_secret=settings.provider_grant_secret.get_secret_value(),
        code_seat_limit=1000,
    )
    provider = create_app(PostgresStore(settings.database_url, config), config)
    provider.dependency_overrides[get_settings] = lambda: settings
    provider_api.get_settings = lambda: settings
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=provider), base_url="http://provider"
    ) as client:
        jobs = BackgroundJobs(
            service,
            lambda: settings,
            provider_client=client,
            retry=RetryPolicy(base_delay=0, max_delay=0, max_inline_delay=0),
        )
        if mode == "after_stage_commit":
            from core.graph import stages

            original_sync = stages.sync_graph

            async def pause_stage(*args):
                if args[-1]["current_gate"] == "access":
                    await asyncio.to_thread(
                        Path(marker).write_text,
                        "stage_committed_before_next_checkpoint",
                        encoding="utf-8",
                    )
                    await asyncio.Future()
                return await original_sync(*args)

            stages.sync_graph = pause_stage
        if mode == "after_tool_commit":

            async def pause(response):
                if response.request.url.path == "/v1/identity/users":
                    await asyncio.to_thread(
                        Path(marker).write_text,
                        "supplier_committed_response_not_delivered",
                        encoding="utf-8",
                    )
                    await asyncio.Future()

            client.event_hooks["response"].append(pause)
        if mode == "after_decision":
            api = FastAPI()
            api.include_router(source_app.router)
            api.exception_handlers.update(source_app.exception_handlers)
            api.dependency_overrides[get_settings] = lambda: settings
            api.state.approvals = service
            api.state.observability = Runtime(settings)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=api), base_url="http://api"
                ) as api_client:
                    response = await api_client.post(
                        f"/v1/approval-requests/{row['id']}/decision",
                        headers={"Authorization": "Bearer lead"},
                        json={
                            "decision": "approve",
                            "reason": "process probe",
                            "gate_id": "foundation",
                            "plan_hash": row["plan_hash"],
                            "operation_id": str(uuid4()),
                        },
                    )
                    assert response.status_code == 200, response.status_code
                    await asyncio.to_thread(
                        Path(marker).write_text,
                        "decision_and_job_committed_before_worker_wakeup",
                        encoding="utf-8",
                    )
                    await asyncio.Future()
            finally:
                await api.state.observability.close()
        else:
            for request_id in await jobs.due():
                if request_id == row["id"]:
                    await jobs.run(request_id)
            if mode == "suspended":
                await asyncio.to_thread(
                    Path(marker).write_text, "durable_gate_suspended", encoding="utf-8"
                )
                await asyncio.Future()
    await policy.aclose()


if __name__ == "__main__":
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(main())
