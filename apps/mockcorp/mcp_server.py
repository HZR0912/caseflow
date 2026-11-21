"""Real MCP stdio server. Connection credentials are never tool arguments."""

import asyncio
import hashlib
import json
import os

from core.assets.contracts import InventoryPageRequest
from core.assets.operations import ASSET_SCHEMAS, McpReply
from core.graph.contracts import Plan
from core.tools.grant import CallAuthorizer, GrantError
from core.tools.provider_auth import validate_provider_call
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool
from pydantic import ValidationError

from apps.api.auth import subject_from_credential
from apps.api.settings import Settings
from apps.mockcorp.asset_operations import execute_asset
from apps.mockcorp.models import CompensationRequest, MockSettings
from apps.mockcorp.preview import SCHEMAS
from apps.mockcorp.service import MockCorp
from apps.mockcorp.store import PostgresStore


def connection_subject(settings, store):
    credential = os.environ.get("CASEFLOW_MCP_BEARER", "").removeprefix("Bearer ")
    hashed = hashlib.sha256(credential.encode()).hexdigest()
    identity = next(
        (i for i in settings.auth_credentials if i.token_sha256 == hashed and i.active), None
    )
    if identity is None:
        raise GrantError(403, "mcp_connection_identity_invalid")
    subject = subject_from_credential(identity)
    with store._connect() as conn:
        member = conn.execute(
            "SELECT active FROM org_members WHERE tenant=%s AND id=%s", (subject.tenant, subject.id)
        ).fetchone()
        if member and not member[0]:
            raise GrantError(403, "subject_inactive")
    return subject


def schemas():
    result = {**SCHEMAS, **ASSET_SCHEMAS}
    return {name: schema.model_json_schema() for name, schema in result.items()} | {
        "inventory.page": InventoryPageRequest.model_json_schema(),
        "plan.preview": Plan.model_json_schema(),
        "saga.compensate": CompensationRequest.model_json_schema(),
        "execution.receipt": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
            "additionalProperties": False,
        },
    }


def invoke(settings, store, name, arguments):
    subject = connection_subject(settings, store)
    token = os.environ.get("CASEFLOW_MCP_AUTHORIZATION", "")
    if name == "inventory.page":
        from core.assets.auth import InventorySigner

        from apps.mockcorp.inventory import read_page

        page = read_page(
            store,
            settings,
            InventorySigner(settings.provider_grant_secret.get_secret_value()),
            token,
            subject,
            InventoryPageRequest.model_validate(arguments),
        )
        return dict(status=200, body=page.model_dump(mode="json"), headers={})
    if name == "plan.preview":
        from core.tools.preview_auth import PreviewSigner

        from apps.mockcorp.authorized_preview import authorized_preview

        body = authorized_preview(
            store,
            settings,
            PreviewSigner(settings.provider_grant_secret.get_secret_value()),
            token,
            subject,
            Plan.model_validate(arguments),
        )
        return dict(status=200, body=body, headers={})
    if subject.role != "system_executor":
        raise GrantError(403, "provider_write_requires_service_identity")
    key = os.environ.get("CASEFLOW_MCP_IDEMPOTENCY_KEY") or None
    call = CallAuthorizer(settings.provider_grant_secret.get_secret_value()).verify(
        token, tenant=subject.tenant, operation=name, arguments=arguments, idempotency_key=key
    )
    if name == "execution.receipt":
        from core.tools.stage_provider import read_stage_receipt

        return dict(
            status=200,
            body=read_stage_receipt(store, settings, subject, call, arguments),
            headers={},
        )
    schema = (
        CompensationRequest if name == "saga.compensate" else {**SCHEMAS, **ASSET_SCHEMAS}[name]
    )
    payload = schema.model_validate(arguments).model_dump(mode="json")
    if name in ASSET_SCHEMAS and call.plan_version != 2:
        raise GrantError(403, "asset_stage_grant_required")
    validate_provider_call(store, settings, subject, call, name, payload, key)
    dry_run = os.environ.get("CASEFLOW_MCP_DRY_RUN") == "true"
    if name == "saga.compensate":
        reply = MockCorp(store, store.settings).compensate(
            subject.tenant,
            payload["source_key"],
            payload["operation"],
            key=key,
            dry_run=dry_run,
            actor=subject.id,
        )
    elif name in ASSET_SCHEMAS:
        reply = execute_asset(store, settings, subject, call, name, payload, key, dry_run=dry_run)
    else:
        from core.tools.stage_provider import commit_guard

        reply = MockCorp(store, store.settings).execute(
            subject.tenant,
            name,
            payload,
            key=key,
            dry_run=dry_run,
            actor=subject.id,
            transaction_guard=commit_guard(settings, subject, call, name),
        )
    # Isolated test crash point: commit survives, client receives no response.
    if (
        settings.env == "test"
        and os.environ.get("CASEFLOW_MCP_EXIT_AFTER_COMMIT") == "true"
        and reply.status < 300
        and not dry_run
    ):
        os._exit(73)
    return dict(status=reply.status, body=reply.body, headers=reply.headers)


async def main():
    settings = Settings.model_validate_json(os.environ["CASEFLOW_MCP_SETTINGS"])
    supplier_settings = MockSettings(
        _env_file=None,
        **json.loads(os.environ.get("CASEFLOW_MCP_SUPPLIER_SETTINGS", "{}")),
    ).model_copy(update={"provider_grant_secret": settings.provider_grant_secret})
    store = PostgresStore(
        settings.database_url,
        supplier_settings,
    )
    server = Server("caseflow-mockcorp", version="1.0.0")

    @server.list_tools()
    async def tools():
        return [
            Tool(
                name=name,
                description="Scoped MockCorp " + name,
                inputSchema=schema,
                outputSchema=McpReply.model_json_schema(),
            )
            for name, schema in schemas().items()
        ]

    @server.call_tool()
    async def call(name, arguments):
        try:
            result = await asyncio.to_thread(invoke, settings, store, name, arguments)
        except (GrantError, ValidationError) as exc:
            result = dict(
                status=exc.status if isinstance(exc, GrantError) else 422,
                body={
                    "error": {
                        "code": exc.detail
                        if isinstance(exc, GrantError)
                        else "invalid_tool_arguments"
                    }
                },
                headers={},
            )
        result = McpReply.model_validate(result).model_dump(mode="json")
        return ([TextContent(type="text", text=json.dumps(result, ensure_ascii=False))], result)

    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
