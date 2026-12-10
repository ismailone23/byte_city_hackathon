"""HTTP surface. Run with exactly one worker: all state is in this process's memory."""

import contextlib
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from nightwatch import compiler
from nightwatch.sequencer import Registry
from nightwatch.validation import ApiError

logging.basicConfig(level=logging.INFO)
WARMUP_RULE = (
    "If the customer's SIM was swapped 60 minutes ago or less, hold it for the analysts as an "
    "account takeover, and keep checking the rest."
)


@contextlib.asynccontextmanager
async def lifespan(_):
    # Warm the HTTPS connection and OpenAI's one-time strict-schema setup before the first night.
    # Not awaited: /health must come up at once.
    compiler.compile_text(WARMUP_RULE)
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
registry = Registry()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/version")
async def version():
    return {"revision": os.environ.get("GIT_SHA", "unknown")}


@app.post("/decide")
async def decide(request: Request):
    try:
        status, body = await registry.handle(await request.body())
    except ApiError as e:
        status, body = e.status, {"error": e.code}
    return JSONResponse(body, status_code=status)
