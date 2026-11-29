"""生成 dev/test 演示访问码、供应方服务凭据与签封密钥。

    uv run python -m scripts.setup_demo_credentials
    uv run python -m scripts.setup_demo_credentials --keep-existing   # 保留已有凭据，只追加

为什么不做成 PowerShell 片段：
- 单字母 `h` 是 Get-History 的内置别名，且**别名优先级高于函数**，自定义 `function H`
  根本不会被调用，`(H $x)` 会去调 Get-History 并报参数类型错误；
- Windows PowerShell 5.1 的 Set-Content 默认按 ANSI 写，会破坏 .env 里的中文注释。

写入纪律：
- 只改认证、服务凭据与签封密钥对应设置，其他行逐字节保留；
- 以 UTF-8 无 BOM 写回，与 Settings 的 `env_file_encoding="utf-8"` 一致；
- 人员访问码只打印一次；服务访问码和签封密钥写入本地 .env，不打印。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
from pathlib import Path

ENV = Path(__file__).resolve().parents[1] / ".env"

# 多角色演示身份：覆盖员工申请、部门主管审批、人事、财务、安全管理员，以及初始化管理员。
DEMO_IDENTITIES = (
    {"user_id": "u_admin", "role": "admin", "tenant": "demo"},
    {
        "user_id": "u_lead",
        "role": "team_lead",
        "tenant": "demo",
        "department_id": "frontend",
        "managed_departments": ["frontend"],
    },
    {
        "user_id": "u_employee",
        "role": "employee",
        "tenant": "demo",
        "department_id": "frontend",
    },
    {"user_id": "u_hr", "role": "hr", "tenant": "demo", "department_id": "frontend"},
    {
        "user_id": "u_finance",
        "role": "finance",
        "tenant": "demo",
        "department_id": "frontend",
        "managed_departments": ["frontend"],
        "roles": ["team_lead"],
        "capabilities": ["procurement.approve_high_amount", "finance.policy.manage"],
        "approval_limit_cents": 2000000,
    },
    {
        "user_id": "u_security",
        "role": "security_admin",
        "tenant": "demo",
        "department_id": "frontend",
        "capabilities": ["provider.inspect_tenant"],
    },
    {"user_id": "svc_mockcorp", "role": "system_executor", "tenant": "demo"},
)


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def build(tokens: list[str], base: list[dict] | None = None) -> str:
    entries = list(base or []) + [
        {**identity, "token_sha256": token_sha256(token)}
        for token, identity in zip(tokens, DEMO_IDENTITIES, strict=True)
    ]
    return json.dumps(entries, ensure_ascii=False, separators=(",", ":"))


def existing(raw: bytes) -> list[dict]:
    for line in raw.decode("utf-8").splitlines():
        if line.startswith("AUTH_CREDENTIALS="):
            value = line.partition("=")[2].strip()
            if not value or value == "[]":
                return []
            try:
                parsed = json.loads(value)
            except ValueError as exc:
                raise SystemExit(f".env 里的 AUTH_CREDENTIALS 不是合法 JSON：{exc}") from exc
            if not isinstance(parsed, list):
                raise SystemExit(".env 里的 AUTH_CREDENTIALS 不是 JSON 数组")
            return parsed
    return []


def rewrite(raw: bytes, credentials: str) -> bytes:
    return rewrite_setting(raw, "AUTH_CREDENTIALS", credentials)


def rewrite_setting(raw: bytes, key: str, value: str) -> bytes:
    """替换单个设置，保留其他设置及原有换行风格。"""
    text = raw.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    replaced = False
    for index, line in enumerate(lines):
        if line.startswith(key + "="):
            lines[index] = key + "=" + value
            replaced = True
    if not replaced:
        if lines and lines[-1] == "":
            lines.insert(len(lines) - 1, key + "=" + value)
        else:
            lines.append(key + "=" + value)
    return newline.join(lines).encode("utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-existing", action="store_true", help="保留已有凭据，只追加演示身份")
    args = parser.parse_args()

    if not ENV.is_file():
        print(f"找不到 {ENV}，请先复制 .env.example", file=sys.stderr)
        return 1

    raw = ENV.read_bytes()
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(
            f".env 不是合法的 UTF-8（{exc}）。Settings 按 utf-8 读取，服务会在启动时失败；"
            "请先用 UTF-8 无 BOM 重新保存该文件。",
            file=sys.stderr,
        )
        return 1

    environment = next(
        (
            line.partition("=")[2].strip().strip("\"'")
            for line in raw.decode("utf-8").splitlines()
            if line.startswith("ENV=")
        ),
        "dev",
    )
    if environment not in {"dev", "test"}:
        print("演示凭据初始化只适用于 ENV=dev/test。", file=sys.stderr)
        return 1

    base = existing(raw) if args.keep_existing else []
    tokens = [secrets.token_urlsafe(32) for _ in DEMO_IDENTITIES]
    updated = rewrite(raw, build(tokens, base))
    grant_secret = secrets.token_urlsafe(48)
    updated = rewrite_setting(updated, "PROVIDER_SERVICE_IDENTITY", tokens[-1])
    updated = rewrite_setting(updated, "PROVIDER_GRANT_SECRET", grant_secret)
    updated = rewrite_setting(updated, "MOCKCORP_PROVIDER_GRANT_SECRET", grant_secret)
    if not any(
        line.startswith("EXECUTION_ENCRYPTION_KEY=") and line.partition("=")[2].strip()
        for line in raw.decode("utf-8").splitlines()
    ):
        from cryptography.fernet import Fernet

        updated = rewrite_setting(
            updated, "EXECUTION_ENCRYPTION_KEY", Fernet.generate_key().decode()
        )
    ENV.write_bytes(updated)

    print("已写入 .env。重启 API 与 worker 后生效：")
    print("  docker compose --profile app up -d --build api worker mockcorp")
    print()
    for token, identity in zip(tokens[:-1], DEMO_IDENTITIES[:-1], strict=True):
        print(f"{identity['user_id']} ({identity['role']}) 访问码：")
        print(f"  {token}")
    print()
    print("个人访问码仅显示一次；服务凭证及调用签名密钥已保存到本地 .env。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
