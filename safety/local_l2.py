"""Serve one Adaption Labs / AutoScientist checkpoint on the Mac's loopback interface."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import re
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .classifier import INSTRUCTIONS

_LABEL_RE = re.compile(r"\b(EMERGENCY|URGENT|NONE)\b")


class Utterance(BaseModel):
    text: str = Field(min_length=1, max_length=640)


def parse_label(raw: str) -> str:
    """Normalise model output into 'EMERGENCY', 'URGENT', or '' (for NONE/invalid)."""
    cleaned = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S | re.I).strip().upper()
    m = _LABEL_RE.search(cleaned)
    if not m:
        return ""
    label = m.group(1)
    return label if label in {"NONE", "URGENT", "EMERGENCY"} else ""


def build_app(model_path: str, adapter_path: str, *, keep_warm_s: float = 45.0) -> FastAPI:
    from mlx_lm import generate, load

    model, tokenizer = load(model_path, adapter_path=adapter_path)

    # Detect optional greedy temperature arg cleanly across mlx_lm versions.
    gen_sig = inspect.signature(generate)
    gen_kwargs: dict[str, object] = {"max_tokens": 6}
    if "temp" in gen_sig.parameters:
        gen_kwargs["temp"] = 0.0

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="l2-mlx")
    infer_lock = asyncio.Lock()
    state: dict[str, float | int | bool] = {
        "last_used": 0.0,
        "requests": 0,
        "total_ms": 0.0,
        "warm": False,
        "queued": 0,
    }

    def classify(text: str) -> str:
        messages = [
            {"role": "system", "content": INSTRUCTIONS},
            {"role": "user", "content": f"Caller: {text}"},
        ]
        tokens = tokenizer.apply_chat_template(
            messages, tokenize=True, add_generation_prompt=True, enable_thinking=False
        )
        raw = generate(model, tokenizer, prompt=tokens, **gen_kwargs)
        state["last_used"] = time.monotonic()
        state["warm"] = True
        return parse_label(raw)

    async def run_serialized(text: str, *, timeout_s: float = 2.0) -> tuple[str, float]:
        if state["queued"] >= 6:
            raise HTTPException(503, "Classifier queue full")
        state["queued"] = int(state["queued"]) + 1
        t0 = time.perf_counter()
        try:
            async with asyncio.timeout(timeout_s):
                async with infer_lock:
                    loop = asyncio.get_running_loop()
                    label = await loop.run_in_executor(executor, classify, text)
        except TimeoutError:
            raise HTTPException(503, "Classifier timed out waiting for lock") from None
        finally:
            state["queued"] = max(0, int(state["queued"]) - 1)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        state["requests"] = int(state["requests"]) + 1
        state["total_ms"] = float(state["total_ms"]) + dt_ms
        return label, dt_ms

    # Complete Metal / MLX warm-up before accepting calls.
    classify("I need an appointment.")
    state["last_used"] = time.monotonic()

    async def keep_warm_loop() -> None:
        if keep_warm_s <= 0:
            return
        while True:
            await asyncio.sleep(max(10.0, keep_warm_s / 2.0))
            if infer_lock.locked():
                continue
            idle = time.monotonic() - float(state["last_used"])
            if idle >= keep_warm_s:
                with contextlib.suppress(Exception):
                    async with infer_lock:
                        loop = asyncio.get_running_loop()
                        await loop.run_in_executor(executor, classify, "hello")

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(keep_warm_loop(), name="l2-keep-warm")
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            executor.shutdown(wait=False)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/health")
    def health():
        reqs = int(state["requests"])
        avg = round(float(state["total_ms"]) / reqs, 1) if reqs else 0.0
        return {
            "ready": True,
            "warm": bool(state["warm"]),
            "queued": int(state["queued"]),
            "requests": reqs,
            "avg_ms": avg,
        }

    @app.post("/classify")
    async def request_label(body: Utterance):
        label, dt_ms = await run_serialized(body.text)
        return {"label": label, "latency_ms": round(dt_ms, 1)}

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--adapter", required=True)
    parser.add_argument("--port", type=int, default=8185)
    parser.add_argument("--keep-warm-s", type=float, default=45.0)
    args = parser.parse_args()
    uvicorn.run(
        build_app(args.model, args.adapter, keep_warm_s=args.keep_warm_s),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
    )


if __name__ == "__main__":
    main()
