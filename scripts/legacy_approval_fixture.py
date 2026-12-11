"""Create historical synthetic requests for the W6-W12 process checks."""

import asyncio
import json
import sys
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from apps.api.auth import get_current_subject
from apps.api.main import app, lifespan
from apps.api.settings import get_settings
from core.graph.onboarding import PlanningRequest
from core.graph.providers import FallbackInterpreter
from core.graph.workflow import HttpPreviewClient, build_planning_graph
from core.memory.recall import RecallInterpreter
from core.memory.service import MemoryService
from core.tools.payload import PreparedApproval
from core.tools.preview_auth import PreviewAuthority
from fastapi.encoders import jsonable_encoder
from fastapi.security import HTTPAuthorizationCredentials


async def freeze(payload):
    settings = get_settings()
    async with lifespan(app):
        token = payload["credential"]
        subject = await get_current_subject(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
            settings,
            SimpleNamespace(app=app),
        )
        if not subject.tenant.startswith(("w6-demo-", "w7-demo-")):
            raise ValueError("historical fixtures require a synthetic demo tenant")
        approval = app.state.approvals
        authority = PreviewAuthority(approval, settings.provider_grant_secret.get_secret_value())
        request = PlanningRequest.model_validate(payload["body"])
        key = payload["key"]
        request_id = str(uuid5(NAMESPACE_URL, json.dumps([subject.tenant, subject.id, key])))

        async def prepare():
            captured = []
            graph = build_planning_graph(
                request,
                subject,
                approval.policy,
                HttpPreviewClient(
                    settings.mockcorp_url, "Bearer " + token, app.state.supplier_client
                ),
                interpreter=RecallInterpreter(
                    FallbackInterpreter(settings.planning_providers),
                    MemoryService(approval),
                    subject,
                ),
                execution_sink=captured.append if approval.cipher else None,
                request_validator=lambda facts: approval.validate_request_facts(subject, facts),
                preview_authorizer=lambda plan, facts: authority.issue(subject, plan, facts),
            )
            snapshot = await graph.ainvoke({"trace": []})
            return PreparedApproval(snapshot, captured[0]) if captured else snapshot

        async with app.state.observability.operation(subject, "approval.submit", request_id):
            return await approval.create(request, subject, key, prepare)


if __name__ == "__main__":
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        result = runner.run(freeze(json.load(sys.stdin)))
        print(json.dumps(jsonable_encoder(result), ensure_ascii=False))
