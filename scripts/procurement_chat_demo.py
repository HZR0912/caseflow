"""Start, inspect or stop one disposable interactive procurement demo."""

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
AREA = ROOT / "tmp" / "procurement-chat-demo"
DATABASE = "postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres"
REDIS = "redis://127.0.0.1:16379/12"
MODEL = "qwen3.8-flash"
OS_KEYS = {
    "SYSTEMROOT",
    "WINDIR",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "SYSTEMDRIVE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "HOME",
    "LANG",
    "LC_ALL",
}
MODEL_FIELDS = (
    "assistant_budget_id",
    "assistant_budget_usd",
    "assistant_budget_unlimited",
    "assistant_round_usd",
)
SECRET_PREFIX = re.compile(rb"\b(?:sk-(?:proj-|svcacct-|ws-)?[\w.-]{20,}|AKIA[A-Z0-9]{16})\b")
HIDDEN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def model_env(dotenv):
    from apps.api.settings import Settings
    from core.assistant.model import ConfiguredModel
    from pydantic_settings import DotEnvSettingsSource

    try:
        config = DotEnvSettingsSource(Settings, env_file=dotenv)()
        models = [
            {**row, "timeout_s": max(float(row.get("timeout_s", 15)), 60.0)}
            for row in config.get("planning_providers", [])
            if row["model"] == MODEL
        ]
        if len(models) != 1:
            raise ValueError
        url = urlsplit(models[0]["base_url"])
        if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
            raise ValueError
        settings = Settings(
            _env_file=None,
            planning_providers=models,
            assistant_model_enabled=True,
            **{name: config[name] for name in MODEL_FIELDS if name in config},
        )
        readiness = ConfiguredModel(settings).readiness()
    except Exception:
        raise SystemExit(f"Invalid project configuration for {MODEL}") from None
    if readiness:
        raise SystemExit(f"Required {MODEL} is not ready: {readiness}")
    return {
        "PLANNING_PROVIDERS": json.dumps(models),
        "ASSISTANT_MODEL_ENABLED": "true",
        **{name.upper(): str(getattr(settings, name)) for name in MODEL_FIELDS},
    }


def isolated_env(directory):
    env = {key: value for key, value in os.environ.items() if key.upper() in OS_KEYS}
    if os.name == "nt" and env.get("LOCALAPPDATA"):
        opa = Path(env["LOCALAPPDATA"]) / "Programs" / "opa"
        env["PATH"] = str(opa) + os.pathsep + env.get("PATH", "")
    return {
        **env,
        "TMP": str(directory),
        "TEMP": str(directory),
        "TMPDIR": str(directory),
        "NO_PROXY": "127.0.0.1,localhost",
    }


def verifier_env(directory, dotenv):
    return {
        **isolated_env(directory),
        "PYTHONPATH": str(directory / "src"),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "ALEMBIC_CONFIG": str(directory / "src" / "alembic.ini"),
        "DATABASE_URL": DATABASE,
        "REDIS_URL": REDIS,
        "ENV": "test",
        "CASEFLOW_DEMO_CONFIG": str(dotenv),
    }


def state(directory, name, body):
    text = json.dumps(body, indent=2)
    fields = {"status", "url", "employee", "probe_employee", "model", "exit_code"}
    if name == "recording-actors.json":
        fields = (
            {"lead", "finance", "hr"}
            if (directory / "verify-business").is_file()
            else {"lead", "finance"}
        )
    if not body.keys() <= fields:
        raise ValueError("Unexpected readiness fields")
    if SECRET_PREFIX.search(text.encode()):
        raise ValueError("Readiness record rejected")
    temp = directory / f"{name}.{uuid4().hex}.tmp"
    temp.write_text(text, encoding="utf-8")
    temp.replace(directory / name)


def restrict_to_owner(path):
    if os.name != "nt":
        path.chmod(0o700 if path.is_dir() else 0o600)
        return
    env = isolated_env(path.parent)
    system = Path(os.environ["SYSTEMROOT"]) / "System32"
    result = subprocess.check_output([system / "whoami.exe", "/user", "/fo", "csv", "/nh"], env=env)
    sid = next(csv.reader([result.decode("ascii", errors="replace").strip()]))[1]
    if not re.fullmatch(r"S-1-[0-9-]+", sid):
        raise ValueError("Could not identify the owner of the private login sheet")
    grant = "(OI)(CI)(F)" if path.is_dir() else "(F)"
    subprocess.run(
        [system / "icacls.exe", path, "/inheritance:r", "/grant:r", f"*{sid}:{grant}"],
        env=env,
        stdout=subprocess.DEVNULL,
        check=True,
    )


def publish_company_logins(directory, url, codes, *, model=None):
    from scripts.procurement_company_directory import PEOPLE

    port = int((directory / "api.port").read_text(encoding="ascii"))
    if (
        not 0 < port < 65536
        or url != f"http://127.0.0.1:{port}/approvals#/assistant"
        or codes.keys() != PEOPLE.keys()
        or len(set(codes.values())) != len(codes)
        or not all(re.fullmatch(r"[A-Za-z0-9_-]{32}", v) for v in codes.values())
    ):
        raise ValueError("Invalid company login sheet")
    labels = {
        "employee": "员工",
        "hr": "HR",
        "manager": "部门主管",
        "senior_manager": "上级主管",
        "finance": "共享财务",
    }
    lines = [
        "# CaseFlow 公司演示登录名单",
        "",
        f"[进入采购助手]({url})",
        "",
        "以下 10 人均可登录。点击上方入口，使用想测试的那一行的工作访问码（不是人员 ID）。"
        "换身份请先退出，再输入另一行的码；刷新页面后可用同一个码重新登录。",
        "",
        "| 姓名 | 人员 ID | 演示身份 | 部门 | 工作访问码 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for person, (name, group, dept) in PEOPLE.items():
        lines.append(f"| {name} | `{person}` | {labels[group]} | {dept} | `{codes[person]}` |")
    lines.extend(
        [
            "",
            "`front` 为前端部，`back` 为后端部，`company` 为公司级。"
            "四名员工的岗位相同，人员 ID 区分具体哪一个人。",
            "部门主管提交的采购由上级主管审批；达到财务审批门槛时，"
            "共享财务在授权额度内另行复核。没有单独的 IT 登录岗位。",
            "",
            "试聊：用许岚登录，输入“给林澈和周宁申请 2 个 ci-seat 席位，用于流水线构建。”"
            "也可以用人员 ID 指明使用人。",
            "",
            "本文件含演示访问码，不要分享或提交。关闭演示后，旧地址和访问码不能用于新实例。"
            "要重建，在项目根目录运行下面的命令；新实例就绪后重新打开本文件。",
            "",
            "```powershell",
            r".\.venv\Scripts\python.exe -m scripts.procurement_chat_demo start --company",
            "```",
            "",
            f"演示实例：`{directory.name}`。重建会使用独立的业务数据。",
            "",
        ]
    )
    text = "\n".join(lines)
    if SECRET_PREFIX.search(text.encode()):
        raise ValueError("Login sheet rejected")
    # Restrict the temporary file before writing any code, then publish the complete sheet.
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        temp = Path(stream.name)
    try:
        restrict_to_owner(temp)
        temp.write_text(text, encoding="utf-8")
        if model is not None:
            state(directory, "ready.json", {"status": "ready", "url": url, "model": model})
        try:
            temp.replace(directory.parent / "company-logins.md")
        except OSError:
            if model is not None:
                (directory / "ready.json").unlink(missing_ok=True)
            raise
    finally:
        temp.unlink(missing_ok=True)


async def verify_company_logins(client, url, codes):
    from scripts.procurement_company_directory import FINANCE_LIMIT_CENTS, PEOPLE, SENIOR, auth_role

    for person, (_, group, dept) in PEOPLE.items():
        headers = {"Authorization": "Bearer " + codes[person]}
        identity_response = await client.get(
            url + "/v1/approval-requests/identity", headers=headers
        )
        if identity_response.status_code != 200:
            raise ValueError(f"Identity unavailable for {person}")
        identity = identity_response.json()
        role = auth_role(group)
        if (identity["id"], identity["role"], identity["department_id"], identity["active"]) != (
            person,
            role,
            dept,
            True,
        ) or not set(identity["roles"]) <= {role}:
            raise ValueError(f"Identity mismatch for {person}")
        if group in {"senior_manager", "finance"} and not {"front", "back"} <= set(
            identity["managed_departments"]
        ):
            raise ValueError(f"Approval department mismatch for {person}")
        if group == "finance" and (
            identity["approval_limit_cents"] != FINANCE_LIMIT_CENTS
            or "procurement.approve_high_amount" not in identity["capabilities"]
        ):
            raise ValueError(f"Finance authority mismatch for {person}")
        if group == "manager":
            context = await client.get(url + "/v1/memory/organization/context", headers=headers)
            if context.status_code != 200 or context.json()["manager_chain"] != [SENIOR]:
                raise ValueError(f"Manager hierarchy mismatch for {person}")
        response = await client.get(url + "/v1/procurement/people", headers=headers)
        if response.status_code != 200:
            raise ValueError(f"Recipient directory unavailable for {person}")
        people = response.json()
        expected = {
            p: (n, d)
            for p, (n, _, d) in PEOPLE.items()
            if p == person
            or group == "senior_manager"
            or (group in {"manager", "hr"} and d == dept)
        }
        items = people["items"]
        if (
            people["department_id"] != dept
            or len(items) != len(expected)
            or {r["id"]: (r.get("display_name"), r["department_id"]) for r in items} != expected
        ):
            raise ValueError(f"Recipient directory mismatch for {person}")


async def activate_company_logins(client, directory, url, codes, model):
    await verify_company_logins(client, url, codes)
    publish_company_logins(directory, url + "/approvals#/assistant", codes, model=model)


def snapshot(directory, config):
    env = isolated_env(directory)
    root = directory / "src"
    inputs = (
        "apps",
        "core",
        "migrations",
        "policies",
        "data",
        "scripts",
        "tests",
        "pyproject.toml",
        "alembic.ini",
    )
    command = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *inputs]
    names = set(subprocess.check_output(command, cwd=ROOT, env=env).decode().split("\0")) - {""}
    copied = {}
    for name in sorted(names):
        source = ROOT / name
        if not source.is_file() or source.is_symlink() or source.name.startswith(".env"):
            continue
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        content = source.read_bytes()
        target.write_bytes(content)
        copied[source] = hashlib.sha256(content).digest()
    if any(
        not p.is_file() or hashlib.sha256(p.read_bytes()).digest() != h for p, h in copied.items()
    ):
        raise SystemExit("Sources changed during capture; restart to capture a consistent snapshot")
    web = root / "apps" / "web"
    original_modules = ROOT / "apps/web/node_modules"
    if os.name == "nt":
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "New-Item -ErrorAction Stop -ItemType Junction -Path $env:JOIN_FROM "
                "-Target $env:JOIN_TO | Out-Null",
            ],
            cwd=directory,
            env={**env, "JOIN_FROM": str(web / "node_modules"), "JOIN_TO": str(original_modules)},
            check=True,
        )
    else:
        (web / "node_modules").symlink_to(original_modules, target_is_directory=True)
    node = shutil.which("node", path=env.get("PATH"))
    for cmd in (
        ("vue-tsc/bin/vue-tsc.js", "--noEmit"),
        ("vite/bin/vite.js", "build", "--outDir", str(directory / "dist")),
    ):
        subprocess.run(
            [node, str(web / "node_modules" / cmd[0]), *cmd[1:]], cwd=web, env=env, check=True
        )
    keys = [row["api_key"].encode() for row in json.loads(config["PLANNING_PROVIDERS"])]
    for path in (directory / "dist").rglob("*"):
        if path.is_symlink() or path.is_junction() or path.name.startswith("."):
            raise SystemExit("Frontend has a hidden file or link")
        if path.is_file():
            content = path.read_bytes()
            if any(key in content for key in keys) or SECRET_PREFIX.search(content):
                raise SystemExit("Frontend rejected by credential check")


def supervise(directory, dotenv):
    source = directory / "src"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            "-c",
            str(source / "pyproject.toml"),
            "-p",
            "tests.conftest",
            "-p",
            "tests.test_p0_p1_http_closure",
            "-p",
            "tests.test_p7_procurement_integration",
            "-p",
            "pytest_asyncio.plugin",
            "-p",
            "no:cacheprovider",
            "-q",
            "--tb=no",
            f"{source / 'scripts/procurement_chat_demo.py'}::test_interactive_chat",
        ],
        cwd=directory,
        env=verifier_env(directory, dotenv),
        check=False,
    )
    state(
        directory,
        "exit.json",
        {
            "status": "stopped" if result.returncode == 0 else "failed",
            "exit_code": result.returncode,
        },
    )


def child(role):
    import uvicorn

    directory = Path.cwd()
    if (directory / ".env").exists() or "CASEFLOW_DEMO_CONFIG" in os.environ:
        raise SystemExit("Service working directory or environment is not isolated")
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        if role == "worker":
            from core.jobs import worker

            worker.QUEUE = os.environ["CASEFLOW_DEMO_QUEUE"]
            runner.run(worker.main())
            return
        if role == "api":
            from apps.api import approvals

            approvals.WEB_DIST = directory / "dist"
        module = "api" if role == "api" else "mockcorp"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            (directory / f"{role}.port").write_text(str(sock.getsockname()[1]), encoding="ascii")
            config = uvicorn.Config(
                f"apps.{module}.main:app", access_log=False, log_level="warning"
            )
            runner.run(uvicorn.Server(config).serve(sockets=[sock]))


def stop_process(process):
    if process.poll() is None:
        process.terminate()
    process.wait(timeout=10)


def launch(stack, directory, role, env):
    model_keys = {
        "PLANNING_PROVIDERS",
        "ASSISTANT_MODEL_ENABLED",
        *(k.upper() for k in MODEL_FIELDS),
    }
    if bool(model_keys & env.keys()) != (role == "api"):
        raise ValueError("Invalid model configuration boundary")
    with (directory / f"{role}.log").open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "scripts.procurement_chat_demo", "_child", role],
            env=env,
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=HIDDEN,
        )
    stack.callback(stop_process, process)
    return process


async def await_http(client, directory, role, process, path):
    import httpx

    deadline = asyncio.get_running_loop().time() + 40
    while process.poll() is None and asyncio.get_running_loop().time() < deadline:
        try:
            port = int((directory / f"{role}.port").read_text(encoding="ascii"))
            url = f"http://127.0.0.1:{port}"
            if (await client.get(url + path, timeout=1)).status_code == 200:
                return url
        except (FileNotFoundError, ValueError, httpx.HTTPError):
            pass
        await asyncio.sleep(0.2)
    raise RuntimeError(f"{role} did not report readiness")


async def await_worker(redis, queue, process):
    deadline = asyncio.get_running_loop().time() + 40
    while process.poll() is None and asyncio.get_running_loop().time() < deadline:
        if redis.exists(queue + ":health-check"):
            return
        await asyncio.sleep(0.2)
    raise RuntimeError("worker did not report readiness")


def session_model_env(directory, dotenv):
    if (directory / "verify-business").is_file() or (directory / "no-model").is_file():
        return {"PLANNING_PROVIDERS": "[]", "ASSISTANT_MODEL_ENABLED": "false"}
    return model_env(dotenv)


async def test_interactive_chat(procurement):
    """Reuse synthetic fixture initialization without running acceptance scenarios."""
    import httpx
    from redis import Redis

    directory = Path.cwd()
    db = os.environ["DATABASE_URL"]
    db_prefix = re.escape(DATABASE.removesuffix("postgres"))
    if not re.fullmatch(db_prefix + r"caseflow_verify_[a-f0-9]{32}", db):
        raise ValueError("Missing disposable verifier database")
    if os.environ["REDIS_URL"] != REDIS or (directory / ".env").exists():
        raise ValueError("Demo environment is not isolated")
    config = procurement["holder"][0]
    company = (directory / "company").is_file()
    actors = config.auth_credentials
    if company:
        from scripts.procurement_company_directory import PEOPLE, prepare_company_directory

        actors = await prepare_company_directory(procurement)
    codes = {item.user_id: token_urlsafe(24) for item in actors}
    credentials = [
        {
            **item.model_dump(mode="json"),
            "token_sha256": hashlib.sha256(codes[item.user_id].encode()).hexdigest(),
        }
        for item in actors
    ]
    grant = token_urlsafe(32)
    queue = "caseflow:procurement-chat-demo:" + directory.name
    env = {
        **isolated_env(directory),
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "DATABASE_URL": db,
        "REDIS_URL": REDIS,
        "ENV": "test",
        "OPA_URL": config.opa_url,
        "AUTH_CREDENTIALS": json.dumps(credentials),
        "MOCKCORP_PROVIDER_GRANT_SECRET": grant,
        "PROVIDER_SERVICE_IDENTITY": codes["service"],
        "PROVIDER_GRANT_SECRET": grant,
        "EXECUTION_ENCRYPTION_KEY": config.execution_encryption_key.get_secret_value(),
    }
    redis = Redis.from_url(REDIS)
    try:
        redis.ping()
        async with httpx.AsyncClient(trust_env=False) as client:
            with ExitStack() as stack:
                supplier = launch(stack, directory, "supplier", env)
                supplier_url = await await_http(client, directory, "supplier", supplier, "/healthz")
                env.update(
                    MOCKCORP_URL=supplier_url,
                    MOCKCORP_TRANSPORT="http",
                    CASEFLOW_DEMO_QUEUE=queue,
                )
                model = session_model_env(directory, Path(os.environ["CASEFLOW_DEMO_CONFIG"]))
                api_env = {**env, **model}
                api = launch(stack, directory, "api", api_env)
                url = await await_http(client, directory, "api", api, "/readyz")
                worker = launch(stack, directory, "worker", env)
                await await_worker(redis, queue, worker)
                employees = (
                    [person for person, (_, group, _) in PEOPLE.items() if group == "employee"]
                    if company
                    else ("emp", "peer")
                )
                for person in employees:
                    headers = {"Authorization": "Bearer " + codes[person]}
                    caps = await client.get(url + "/v1/workspace/capabilities", headers=headers)
                    catalog = await client.get(url + "/v1/procurement/catalog", headers=headers)
                    assert caps.raise_for_status().json()["can_request_procurement"]
                    assert catalog.raise_for_status().json()["items"]
                page = await client.get(url + "/approvals")
                assert "/approval-assets/" in page.raise_for_status().text
                verify_business = (directory / "verify-business").is_file()
                if verify_business or (directory / "recording").is_file():
                    actors = ("lead", "finance", "hr") if verify_business else ("lead", "finance")
                    state(
                        directory,
                        "recording-actors.json",
                        {person: codes[person] for person in actors},
                    )
                model_name = MODEL if model["ASSISTANT_MODEL_ENABLED"] == "true" else "disabled"
                if company:
                    await activate_company_logins(
                        client,
                        directory,
                        url,
                        {person: codes[person] for person in PEOPLE},
                        model_name,
                    )
                else:
                    state(
                        directory,
                        "ready.json",
                        {
                            "status": "ready",
                            "url": url + "/approvals#/assistant",
                            "model": model_name,
                            "employee": codes["emp"],
                            "probe_employee": codes["peer"],
                        },
                    )
                while not (directory / "stop").exists():
                    if any(p.poll() is not None for p in (api, worker, supplier)):
                        raise RuntimeError("A demo service exited")
                    await asyncio.sleep(0.5)
    finally:
        redis.delete(queue, queue + ":health-check")
        redis.close()


def employee_next():
    import httpx

    config = model_env(ROOT / ".env")
    provider = json.loads(config["PLANNING_PROVIDERS"])[0]
    history = json.load(sys.stdin)
    if (
        not isinstance(history, list)
        or len(history) > 16
        or any(
            set(turn) != {"role", "content"}
            or turn["role"] not in {"user", "assistant"}
            or not isinstance(turn["content"], str)
            or len(turn["content"]) > 5000
            for turn in history
        )
    ):
        raise SystemExit("Invalid synthetic chat history")
    goal = (
        "你在软件采购聊天窗口扮演普通员工。目标：为自己配研发工具、看看能否省钱、谈妥再决定。"
        "只输出你准备发给采购助手的下一句话。决定停止时只输出 STOP。"
    )
    if not history:
        history = [{"role": "user", "content": "请发出你的第一句话。"}]
    try:
        with httpx.Client(trust_env=False, timeout=60, follow_redirects=False) as client:
            response = client.post(
                provider["base_url"].rstrip("/") + "/chat/completions",
                headers={"Authorization": "Bearer " + provider["api_key"]},
                json={
                    "model": MODEL,
                    "max_tokens": 2048,
                    "messages": [
                        {"role": "system", "content": goal},
                        *history,
                    ],
                },
            )
            text = response.raise_for_status().json()["choices"][0]["message"]["content"].strip()
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise SystemExit("Employee model did not return a usable response") from None
    if not text or provider["api_key"] in text or SECRET_PREFIX.search(text.encode()):
        raise SystemExit("Employee response rejected")
    print(text)


def session_dir(session):
    directory = AREA / (session or "")
    if (
        not re.fullmatch(r"[a-f0-9]{32}", session or "")
        or not directory.is_dir()
        or directory.resolve() != directory
    ):
        raise SystemExit("Unknown procurement chat demo session")
    return directory


def start_session(record_from=None, *, verify_business=False, company=False, no_model=False):
    directory = AREA / uuid4().hex
    if AREA.resolve() != AREA:
        raise SystemExit("Demo workspace must not be redirected")
    directory.mkdir(parents=True)
    if company:
        restrict_to_owner(directory)
        (directory / "company").touch()
    if verify_business:
        (directory / "verify-business").touch()
    if no_model:
        (directory / "no-model").touch()
    if record_from is None:
        snapshot(directory, session_model_env(directory, ROOT / ".env"))
    else:
        model_env(ROOT / ".env")
        shutil.copytree(
            record_from / "src",
            directory / "src",
            ignore=shutil.ignore_patterns("node_modules", "__pycache__"),
        )
        shutil.copytree(record_from / "dist", directory / "dist")
        # Keep business code and compiled assets frozen; overlay only the demo supervisor.
        shutil.copyfile(__file__, directory / "src/scripts/procurement_chat_demo.py")
        (directory / "recording").touch()
    env = {**isolated_env(directory), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    with (directory / "verifier.log").open("wb") as log:
        subprocess.Popen(
            [sys.executable, "-m", "scripts.procurement_chat_demo", "_supervise", directory.name],
            env=env,
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=HIDDEN,
        )
    print(json.dumps({"session": directory.name, "status": "starting"}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "start",
            "recording-clone",
            "stop",
            "status",
            "employee-next",
            "_supervise",
            "_child",
        ),
    )
    parser.add_argument("session", nargs="?")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--company", action="store_true", help="publish the private employee login sheet"
    )
    mode.add_argument(
        "--verify-business", action="store_true", help="disable the model and expose demo roles"
    )
    parser.add_argument(
        "--no-model", action="store_true", help="disable paid models for this instance"
    )
    args = parser.parse_args()
    if args.no_model and args.action != "start":
        parser.error("--no-model requires start")
    if args.verify_business and args.action != "start":
        parser.error("--verify-business requires start")
    if args.company and args.action != "start":
        parser.error("--company requires start")
    if args.action == "_child":
        child(args.session)
    elif args.action == "employee-next":
        employee_next()
    elif args.action == "start":
        start_session(
            verify_business=args.verify_business, company=args.company, no_model=args.no_model
        )
    elif args.action == "recording-clone":
        start_session(session_dir(args.session))
    else:
        directory = session_dir(args.session)
        if args.action == "_supervise":
            supervise(directory, ROOT / ".env")
        elif args.action == "stop":
            (directory / "stop").touch()
            print("Stop requested for this session only. Check status for database cleanup.")
        else:
            for name in ("exit.json", "ready.json"):
                path = directory / name
                if path.is_file():
                    print(path.read_text(encoding="utf-8"))
                    return
            print('{"status":"starting"}')


if __name__ == "__main__":
    main()
