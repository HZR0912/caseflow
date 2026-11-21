"""Independent worker crash/restart probe using the actual MCP supplier process."""

import asyncio
import os
import sys
from pathlib import Path

from apps.api.auth import subject_from_credential
from apps.api.settings import Settings
from core.graph.approval_service import ApprovalService
from core.jobs.service import BackgroundJobs
from core.policy.opa_client import PolicyClient
from core.tools.grant import CallAuthorizer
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

        class PauseAfterCommit(McpToolGateway):
            async def call(self, step, arguments, key, *, dry_run=False):
                result = await super().call(step, arguments, key, dry_run=dry_run)
                if dry_run:
                    return result
                assert result.status == "succeeded"
                if os.environ.get("CASEFLOW_MCP_PAUSE_OPERATION", step.operation) != step.operation:
                    return result
                await asyncio.to_thread(
                    Path(sys.argv[2]).write_text,
                    "MCP committed; worker result not persisted",
                    encoding="utf-8",
                )
                await asyncio.Future()

        jobs.gateway_factory = lambda config, _: PauseAfterCommit(
            config,
            "Bearer " + settings.provider_service_identity.get_secret_value(),
            authorizer=CallAuthorizer(settings.provider_grant_secret.get_secret_value()),
        )
    try:
        for due in await jobs.due():
            if due == request_id:
                await jobs.run(due)
    finally:
        await policy.aclose()


if __name__ == "__main__":
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(main())
