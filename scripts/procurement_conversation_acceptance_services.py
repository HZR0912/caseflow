"""Start the product API, worker and isolated supplier with run-local config."""

import asyncio
import logging
import os
import sys
from pathlib import Path

import uvicorn
from fastapi.staticfiles import StaticFiles
from starlette.routing import Mount


def main():
    service, port = sys.argv[1:]
    assert not os.path.exists(".env")
    from core.jobs import worker

    worker.QUEUE = os.environ["CASEFLOW_ACCEPTANCE_QUEUE"]
    if service == "api":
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
    with asyncio.Runner(loop_factory=factory) as runner:
        if service == "worker":
            runner.run(worker.main())
        else:
            server = uvicorn.Server(
                uvicorn.Config(
                    app, host="127.0.0.1", port=int(port), access_log=False, log_level="warning"
                )
            )
            runner.run(server.serve())


if __name__ == "__main__":
    main()
