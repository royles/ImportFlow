"""A stand-in model endpoint: OpenAI-style chat completions and audio transcriptions.

`state["replies"]` is a queue of what to answer next: a dict becomes the JSON text of the
reply, a str is sent as it is, and an int is an HTTP status to fail with. Every request is kept
in `state["requests"]` so tests can check what was sent.
"""

import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

state: dict = {"replies": [], "requests": [], "reject_response_format": False, "delay": 0}
app = FastAPI()


def reset() -> None:
    state["replies"].clear()
    state["requests"].clear()
    state["reject_response_format"] = False
    state["delay"] = 0


def _next():
    return state["replies"].pop(0) if state["replies"] else {"ok": True}


async def _answer(request: Request, wrap):
    body = await request.json()
    state["requests"].append({"path": request.url.path, "headers": dict(request.headers), "body": body})
    if state["delay"]:
        await asyncio.sleep(state["delay"])
    if state["reject_response_format"] and "response_format" in body:
        return JSONResponse({"error": {"message": "response_format is not supported"}}, status_code=400)
    reply = _next()
    if isinstance(reply, int):
        return JSONResponse({"error": {"message": "boom"}}, status_code=reply)
    text = reply if isinstance(reply, str) else json.dumps(reply)
    return JSONResponse(wrap(text))


@app.post("/v1/chat/completions")
async def chat(request: Request):
    return await _answer(request, lambda text: {"choices": [{"message": {"role": "assistant", "content": text}}], "usage": {"total_tokens": 42}})


@app.post("/v1/audio/transcriptions")
async def transcriptions(request: Request):
    raw = await request.body()
    state["requests"].append({"path": request.url.path, "headers": dict(request.headers), "raw": raw})
    reply = _next()
    if isinstance(reply, int):
        return JSONResponse({"error": {"message": "boom"}}, status_code=reply)
    return JSONResponse({"text": reply if isinstance(reply, str) else "hello from the clip"})
