"""HTTP surface. Run with exactly one worker: all state is in this process's memory."""
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from nightwatch.sequencer import Registry
from nightwatch.validation import ApiError

logging.basicConfig(level=logging.INFO)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
registry = Registry()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    try:
        status, body = await registry.handle(await request.body())
    except ApiError as e:
        status, body = e.status, {"error": e.code}
    return JSONResponse(body, status_code=status)
