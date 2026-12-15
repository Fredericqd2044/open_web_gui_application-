"""Run the internal chat API, the account-linking page and the upload API in ONE process.

  * :8000  OpenAI-compatible API for Open WebUI. Docker network only; never
           published to the host.
  * :8001  Account-linking page. Published on 127.0.0.1 only. Serves /link*
           routes exclusively; the chat API is not reachable on this port.
  * :8010  .dat upload API for the browser (uploads_app.py). Docker network
           only; the Open WebUI gateway proxies /cloudmr-api/uploads/ to it,
           same origin as Open WebUI. Serves those routes exclusively.

One process is required: CloudMR tokens, sessions and uploads are held in memory.
"""

import asyncio
import logging

import uvicorn

from link_app import app as link_app
from main import app as api_app
from uploads_app import app as uploads_app


# httpx logs full request URLs at INFO; keep outbound URLs out of the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)


async def serve() -> None:
    servers = [
        uvicorn.Server(uvicorn.Config(api_app, host="0.0.0.0", port=8000, log_level="info")),
        # No access log: linking URLs carry single-use codes.
        uvicorn.Server(uvicorn.Config(link_app, host="0.0.0.0", port=8001, log_level="info",
                                      access_log=False)),
        # No access log: upload handles are in the paths; uploads_app logs its own events.
        uvicorn.Server(uvicorn.Config(uploads_app, host="0.0.0.0", port=8010, log_level="info",
                                      access_log=False)),
    ]
    tasks = [asyncio.create_task(s.serve()) for s in servers]
    # If any server stops (signal or failure), stop the others too.
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for s in servers:
        s.should_exit = True
    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(serve())
