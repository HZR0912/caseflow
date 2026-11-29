"""Test-only process loss after an actual MCP expiry effect, before journal persistence."""

import asyncio
import os
import sys
from pathlib import Path

from apps.api.auth import subject_from_credential
from apps.api.settings import Settings
from core.graph.approval_service import ApprovalService
from core.jobs.service import BackgroundJobs
from core.policy.opa_client import PolicyClient
from core.tools.mcp_gateway import McpToolGateway
from core.tools.payload import PlanCipher


async def main():
    settings = Settings.model_validate_json(os.environ["CASEFLOW_MCP_SETTINGS"])
    assert "/caseflow_verify_" in settings.database_url
    request_id = os.environ["CASEFLOW_MCP_REQUEST_ID"]
    policy = PolicyClient(settings.opa_url)
    approvals = ApprovalService(
        settings.database_url,
        policy,
        cipher=PlanCipher(settings.execution_encryption_key.get_secret_value()),
        approvers_provider=lambda: [
            subject_from_credential(i).model_dump(mode="json") for i in settings.auth_credentials
        ],
    )
    jobs = BackgroundJobs(approvals, lambda: settings)
    if sys.argv[1] == "crash":
        original = McpToolGateway.call

        async def pause(gateway, step, arguments, key, *, dry_run=False):
            result = await original(gateway, step, arguments, key, dry_run=dry_run)
            if not dry_run and result.status == "succeeded":
                assert step.operation == "code.revoke_member"
                await asyncio.to_thread(
                    Path(sys.argv[2]).write_text, "actual MCP commit; journal not persisted"
                )
                await asyncio.Future()
            return result

        McpToolGateway.call = pause
    try:
        # Scan PostgreSQL, without Redis, even when this is a fresh OS process.
        for due in await jobs.due():
            if due == request_id:
                await jobs.run(due)
    finally:
        await policy.aclose()


if __name__ == "__main__":
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(main())
