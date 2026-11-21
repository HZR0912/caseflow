"""配置：一律从环境变量 / .env 读取，不在代码里写地址和密钥。"""

from __future__ import annotations

from functools import lru_cache

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AuthCredential(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    user_id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    tenant: str = Field(min_length=1)
    roles: list[str] = Field(default_factory=list)
    department_id: str | None = Field(default=None, min_length=1)
    managed_departments: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    approval_limit_cents: int | None = Field(default=None, strict=True, ge=0)
    active: bool = True


class PlanningProvider(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    base_url: str
    model: str
    api_key: SecretStr
    timeout_s: float = Field(default=15, gt=0, le=60)
    input_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    output_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://caseflow:caseflow_dev_pw@127.0.0.1:5432/caseflow"
    redis_url: str = "redis://127.0.0.1:6379/0"
    opa_url: str = "http://127.0.0.1:8181"
    opa_timeout_s: float = 2.0
    mockcorp_url: str = "http://127.0.0.1:8001"
    mockcorp_transport: str = Field(default="http", pattern=r"^(http|mcp_stdio)$")
    approval_ttl_hours: int = Field(default=24, ge=1, le=168)
    background_authorization_hours: int = Field(default=24, ge=1, le=168)
    background_max_failures: int = Field(default=6, ge=1, le=20)
    execution_encryption_key: SecretStr = Field(default=SecretStr(""), repr=False)
    planning_providers: list[PlanningProvider] = Field(default_factory=list, repr=False)
    # D3 is opt-in. One approval ID has a durable, process-independent spending ceiling.
    assistant_model_enabled: bool = False
    assistant_budget_id: str = Field(default="", max_length=100)
    assistant_budget_usd: float = Field(default=0, ge=0, le=100, allow_inf_nan=False)
    # Explicit opt-out of the cumulative ceiling for real use. It applies only when no
    # budget ID and amount are pinned; approved evaluation batches keep their ceiling.
    # Per-run limits (assistant_round_usd, call/tool/token caps) always apply.
    assistant_budget_unlimited: bool = False
    assistant_round_usd: float = Field(default=0.02, gt=0, le=1, allow_inf_nan=False)
    env: str = "dev"
    observation_enabled: bool = False
    otel_exporter_otlp_traces_endpoint: str = ""
    langfuse_base_url: str = "http://127.0.0.1:13000"
    langfuse_public_key: SecretStr = Field(default=SecretStr(""), repr=False)
    langfuse_secret_key: SecretStr = Field(default=SecretStr(""), repr=False)
    auth_credentials: list[AuthCredential] = Field(default_factory=list, repr=False)
    # 供应方只接受专用受限服务身份；它由服务端配置签发，不等于任何业务用户。
    provider_service_identity: SecretStr = Field(default=SecretStr(""), repr=False)
    provider_grant_secret: SecretStr = Field(default=SecretStr(""), repr=False)

    @model_validator(mode="after")
    def unique_credentials(self) -> Settings:
        hashes = [credential.token_sha256 for credential in self.auth_credentials]
        if len(hashes) != len(set(hashes)):
            raise ValueError("AUTH_CREDENTIALS contains duplicate token digests")
        if self.env not in {"dev", "test"} and any(
            "admin" in {identity.role, *identity.roles} for identity in self.auth_credentials
        ):
            raise ValueError("admin credentials are restricted to dev/test initialization")
        return self

    @model_validator(mode="after")
    def provider_identity_is_scoped(self) -> Settings:
        """服务身份必须显式声明为 system_executor，不能拿业务用户的访问码顶替。"""
        if not self.provider_service_identity.get_secret_value():
            return self
        import hashlib

        digest = hashlib.sha256(
            self.provider_service_identity.get_secret_value().encode()
        ).hexdigest()
        match = [
            identity
            for identity in self.auth_credentials
            if identity.role == "system_executor"
            and identity.active
            and identity.token_sha256 == digest
        ]
        if not match:
            raise ValueError(
                "provider service identity requires an AUTH_CREDENTIALS entry "
                "with role system_executor"
            )
        return self


@lru_cache(maxsize=0)
def get_settings() -> Settings:
    return Settings()
