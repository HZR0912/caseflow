"""Start the product API, worker and isolated supplier with run-local config."""

import asyncio
import logging
import os
import socket
import sys
from pathlib import Path

import uvicorn
from fastapi.staticfiles import StaticFiles
from starlette.routing import Mount


def bind_service_socket(port: int, port_file: str | Path | None = None) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
        if port_file:
            target = Path(port_file)
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(target.name + ".tmp")
            temp.write_text(str(sock.getsockname()[1]), encoding="utf-8")
            os.replace(temp, target)
        return sock
    except Exception:
        sock.close()
        raise


def install_product_budget(env):
    formal = env.get("CASEFLOW_FORMAL_BUDGET")
    live = env.get("CASEFLOW_LIVE_BUDGET")
    if live and formal:
        raise ValueError("acceptance-budget-conflict")
    if live:
        from scripts.procurement_v2_live_budget import guard_live_product

        guard_live_product(live)
    elif formal:
        from scripts.procurement_formal_budget import guard_product

        guard_product(formal)


def main():
    service, port = sys.argv[1:]
    assert not os.path.exists(".env")
    from core.jobs import worker

    worker.QUEUE = os.environ["CASEFLOW_ACCEPTANCE_QUEUE"]
    if service == "api":
        install_product_budget(os.environ)
        from apps.api import approvals
        from apps.api import main as api

        approvals.WEB_DIST = Path(os.environ["CASEFLOW_ACCEPTANCE_DIST"])
        # Change only the static distribution path, not any business handler.
        app = api.app
        app.router.routes.insert(
            0, Mount("/approval-assets", app=StaticFiles(directory=approvals.WEB_DIST))
        )
    elif service == "supplier":
        from apps.mockcorp.main import app
    else:
        assert service == "worker"
    logging.basicConfig(level=logging.INFO)
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    port_num = int(port)
    port_file = os.environ.get("CASEFLOW_ACCEPTANCE_PORT_FILE")
    with asyncio.Runner(loop_factory=factory) as runner:
        if service == "worker":
            runner.run(worker.main())
        elif port_num == 0 or port_file:
            sock = bind_service_socket(port_num, port_file)
            try:
                server = uvicorn.Server(
                    uvicorn.Config(
                        app,
                        host="127.0.0.1",
                        port=sock.getsockname()[1],
                        access_log=False,
                        log_level="warning",
                    )
                )
                runner.run(server.serve(sockets=[sock]))
            finally:
                sock.close()
        else:
            server = uvicorn.Server(
                uvicorn.Config(
                    app, host="127.0.0.1", port=port_num, access_log=False, log_level="warning"
                )
            )
            runner.run(server.serve())


if __name__ == "__main__":
    main()
