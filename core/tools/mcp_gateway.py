"""SDK initialize/list_tools/call_tool across an independent stdio process."""

import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import anyio
import httpx
from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from core.assets.operations import ASSET_SCHEMAS, McpReply
from core.tools.gateway import HttpToolGateway, ToolResult, classify
from core.tools.grant import GrantError

ROOT = str(Path(__file__).resolve().parents[2])
logger = logging.getLogger(__name__)


async def _drain_shutdown(stream):
    """Consume late notifications only after ClientSession has stopped receiving."""
    async with stream:
        async for _ in stream:
            pass


@asynccontextmanager
async def _session(params):
    # ClientSession closes its receive stream before stdio closes the child stdin.
    # Keep one receiver alive across that interval so late server notifications do
    # not raise BrokenResourceError in the SDK stdout reader. Never compete with
    # the active session, suppress transport failures, or manufacture a result.
    async with anyio.create_task_group() as shutdown, stdio_client(params) as (read, write):
        tail = read.clone()
        try:
            async with ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=20)
            ) as session:
                yield session
        finally:
            shutdown.start_soon(_drain_shutdown, tail)


def _build_child_env() -> dict[str, str]:
    child_env = dict(os.environ)
    for target in ("SYSTEMROOT", "PATH"):
        if target not in child_env:
            for key, value in os.environ.items():
                if key.upper() == target:
                    child_env[target] = value
                    break
    pythonpath_entries = [p for p in child_env.get("PYTHONPATH", "").split(os.pathsep) if p]
    site_packages = Path(ROOT) / ".venv" / "Lib" / "site-packages"
    for extra in (
        ROOT,
        str(site_packages),
        str(site_packages / "win32"),
        str(site_packages / "win32" / "lib"),
    ):
        if extra not in pythonpath_entries and Path(extra).exists():
            pythonpath_entries.append(extra)
    if pythonpath_entries:
        child_env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)
    return child_env


class McpToolGateway(HttpToolGateway):
    def __init__(self, settings, bearer, *, settings_provider=None, **kwargs):
        super().__init__(settings.mockcorp_url, bearer, **kwargs)
        self.settings = settings
        self.settings_provider = settings_provider or (lambda: self.settings)
        self.exit_after_commit = False

    async def protocol(self, name, payload, *, token="", key=None, dry_run=False):
        from apps.mockcorp.models import MockSettings

        current_settings = self.settings_provider()
        config = current_settings.model_dump(mode="json", exclude={"planning_providers"})
        for field in (
            "execution_encryption_key",
            "provider_grant_secret",
            "provider_service_identity",
        ):
            config[field] = getattr(current_settings, field).get_secret_value()
        child_env = _build_child_env()
        child_env.update(
            {
                "PYTHONIOENCODING": "utf-8",
                "CASEFLOW_MCP_SETTINGS": json.dumps(config),
                "CASEFLOW_MCP_SUPPLIER_SETTINGS": MockSettings(_env_file=None).model_dump_json(
                    exclude={"provider_grant_secret"}
                ),
                "CASEFLOW_MCP_BEARER": self.bearer,
                "CASEFLOW_MCP_AUTHORIZATION": token,
                "CASEFLOW_MCP_IDEMPOTENCY_KEY": key or "",
                "CASEFLOW_MCP_DRY_RUN": str(dry_run).lower(),
                "CASEFLOW_MCP_EXIT_AFTER_COMMIT": str(self.exit_after_commit).lower(),
            }
        )
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "apps.mockcorp.mcp_server"],
            cwd=ROOT,
            env=child_env,
        )
        async with _session(params) as session:
            initialized = await session.initialize()
            logger.info(
                "mcp_initialized server=%s protocol=%s",
                initialized.serverInfo.name,
                initialized.protocolVersion,
            )
            discovered = await session.list_tools()
            tools = {t.name: t for t in discovered.tools}
            logger.info("mcp_tools_listed count=%s", len(tools))
            if name is None:
                return tools
            if name not in tools:
                raise GrantError(403, "mcp_tool_not_discovered")
            from apps.mockcorp.mcp_server import schemas

            if (
                tools[name].inputSchema != schemas()[name]
                or tools[name].outputSchema != McpReply.model_json_schema()
            ):
                raise GrantError(403, "mcp_tool_schema_changed")
            Draft202012Validator(tools[name].inputSchema).validate(payload)
            result = await session.call_tool(name, payload)
            if result.isError or len(result.content) != 1 or result.content[0].type != "text":
                raise GrantError(502, "mcp_result_invalid")
            envelope = McpReply.model_validate_json(result.content[0].text).model_dump(mode="json")
            if result.structuredContent != envelope:
                raise GrantError(502, "mcp_result_inconsistent")
            logger.info("mcp_tool_completed tool=%s status=%s", name, envelope["status"])
            return httpx.Response(
                envelope["status"],
                json=envelope["body"],
                headers=envelope["headers"],
                request=httpx.Request("POST", "http://mcp.local/" + name),
            )

    async def call(self, step, arguments, key, *, dry_run=False):
        from apps.mockcorp.preview import SCHEMAS

        schema = ({**SCHEMAS, **ASSET_SCHEMAS})[step.operation]
        payload = schema.model_validate(arguments).model_dump(mode="json")
        token = self.call_authorization(step, payload, key)
        try:
            response = await self.protocol(
                step.operation, payload, token=token, key=key, dry_run=dry_run
            )
        except GrantError:
            raise
        except Exception:
            return ToolResult("retryable", "mcp_transport_error", outcome_unknown=not dry_run)
        if dry_run and response.status_code == 200 and response.json().get("dry_run") is True:
            return ToolResult("previewed")
        return classify(response, step.operation, arguments)

    async def receipt(self, step, key):
        grant = self.grant
        if grant is None or grant.plan_version != 2 or step.id not in grant.steps:
            raise GrantError(403, "receipt_grant_required")
        body = {"key": key}
        token = self.authorizer.issue(
            tenant=grant.tenant,
            request_id=grant.request_id,
            plan_hash=grant.plan_hash,
            step_id=step.id,
            operation="execution.receipt",
            arguments=body,
            policy_version=grant.policy_version,
            approved_by=grant.approved_by,
            parent_request_id=grant.request_id,
            gate_id=grant.gate_id,
            stage_id=grant.stage_id,
            plan_version=2,
            contract_digest=grant.contract_digest,
        )
        try:
            response = await self.protocol("execution.receipt", body, token=token)
            if response.status_code == 200:
                value = response.json()
                if value["status"] == "missing":
                    return ToolResult("missing", "receipt_missing")
                if value["status"] == "committed":
                    return ToolResult("succeeded", result_id=value["result_id"], replayed=True)
        except Exception:
            pass
        return ToolResult("human_required", "receipt_unavailable", outcome_unknown=True)

    def validate_bound_call(self, step, payload):
        if step.operation in ASSET_SCHEMAS and (self.grant is None or self.grant.plan_version != 2):
            raise GrantError(403, "asset_stage_grant_required")
        super().validate_bound_call(step, payload)
        if step.operation in ASSET_SCHEMAS:
            b = self.grant.resource_bindings.get(step.id)
            if (
                not b
                or b.resource_id != payload["resource_id"]
                or b.expected_version != payload["expected_version"]
            ):
                raise GrantError(403, "asset_resource_binding_mismatch")

    async def compensate(self, operation, source_key, key):
        headers = self.compensation_headers(operation, source_key, key)
        try:
            response = await self.protocol(
                "saga.compensate",
                {"operation": operation, "source_key": source_key},
                token=headers.get("X-Caseflow-Call-Authorization", ""),
                key=key,
            )
        except GrantError:
            raise
        except Exception:
            return ToolResult("retryable", "mcp_transport_error", outcome_unknown=True)
        return classify(response, "saga.compensate")


class McpReadClient:
    """Transport adapter; existing inventory/preview services retain their validators."""

    def __init__(self, settings, bearer):
        self.gateway = McpToolGateway(settings, bearer)

    async def post(self, url, *, json, headers, **kwargs):
        from urllib.parse import urlsplit

        path = urlsplit(str(url)).path
        if path == "/v1/inventory/page":
            from core.assets.auth import HEADER

            operation, token = "inventory.page", headers.get(HEADER, "")
        elif path == "/v1/preview":
            from core.tools.preview_auth import HEADER

            operation, token = "plan.preview", headers.get(HEADER, "")
        else:
            raise GrantError(403, "mcp_read_operation_not_allowed")
        return await self.gateway.protocol(operation, json, token=token)


def preview_client(settings, bearer):
    from core.graph.workflow import HttpPreviewClient

    return HttpPreviewClient(settings.mockcorp_url, bearer, McpReadClient(settings, bearer))
