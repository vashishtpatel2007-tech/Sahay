"""Supervisor access, call summaries, and an in-memory audio tap for the browser console."""

from __future__ import annotations

import asyncio
import contextlib
import base64
import hashlib
from datetime import datetime, timezone
from functools import cache
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlsplit
from typing import TYPE_CHECKING

from aiohttp import WSMsgType, web
import httpx
from uroman import Uroman

from .core import events as ev
from . import tenant
from .extraction import MAX_DOCUMENT_BYTES, document_type, extract_document, extract_hospital_data

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


UI_DIR = Path(__file__).with_name("supervisor_ui")
COOKIE = "sahay_supervisor"
SESSION_SECONDS = 8 * 60 * 60
INDIC_NAME_PART = re.compile(r"[\u0900-\u0dff\u200c\u200d]+")
NAME_SPELLINGS = {"पटेल": "Patel", "પટેલ": "Patel"}
TOOL_SUMMARY = {
    "check_availability": "availability_checked",
    "hold_slot": "slot_held",
    "confirm_booking": "booking_confirmed",
    "verify_identity": "identity_checked",
    "list_appointments": "appointments_checked",
    "reschedule_appointment": "appointment_moved",
    "cancel_appointment": "appointment_cancelled",
    "get_clinic_info": "clinic_info_checked",
    "request_report_copy": "report_request_queued",
    "resend_confirmation": "booking_confirmation_requested",
}


def staff_token(code: bytes) -> str:
    return hashlib.sha256(b"sahay-staff:v1:" + code).hexdigest()


@cache
def _name_romanizer() -> Uroman:
    return Uroman()


def latin_name(name: str) -> str:
    def romanize(part: re.Match[str]) -> str:
        word = part.group().replace("\u200c", "").replace("\u200d", "")
        return NAME_SPELLINGS.get(word) or _name_romanizer().romanize_string(word).capitalize()

    return INDIC_NAME_PART.sub(romanize, name)


def snapshot_name_labels(data: dict) -> dict[str, str]:
    names = {
        name
        for rows in (
            *(data.get(section, []) for section in ("visits", "patients", "queue", "waitlist", "schedule", "on_call")),
            data.get("directory", {}).get("doctors", []),
        )
        for row in rows
        for name in (row.get("patient"), row.get("doctor"), row.get("display_name"))
        if isinstance(name, str) and INDIC_NAME_PART.search(name)
    }
    return {name: latin_name(name) for name in names}


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def supervisor_code(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(18) + "\n")
    return path.read_bytes().strip()


class LiveCall:
    def __init__(self, desk: SupervisorDesk, call_id: str) -> None:
        self.desk = desk
        self.call_id = call_id
        self.phase = "incoming"
        self.priority = 0
        self.intent = "unknown"
        self.summary_code = "connecting"
        self.started_at = self.updated_at = timestamp()
        self.ended_at: str | None = None
        self.acknowledged = False
        self.revision = 0
        self.listeners: set[asyncio.Queue] = set()
        self.operator: web.WebSocketResponse | None = None
        self.control_lock = asyncio.Lock()
        self.patient_name: str | None = None
        self.set_staff: Callable[[bool], Awaitable[None]] | None = None
        self.staff_audio: Callable[[bytes], Awaitable[None]] | None = None

    def record(self) -> dict:
        return {
            "call_id": self.call_id, "revision": self.revision, "phase": self.phase,
            "priority": self.priority, "intent": self.intent, "summary_code": self.summary_code,
            "started_at": self.started_at, "updated_at": self.updated_at, "ended_at": self.ended_at,
            "acknowledged": self.acknowledged,
        }

    def view(self) -> dict:
        return {
            **self.record(), "listeners": len(self.listeners), "patient_name": self.patient_name,
            "patient_name_latin": latin_name(self.patient_name) if self.patient_name else None,
        }

    def change(self, **fields) -> None:
        if self.ended_at or all(getattr(self, key) == value for key, value in fields.items()):
            return
        for key, value in fields.items():
            setattr(self, key, value)
        self.updated_at = timestamp()
        self.revision += 1
        self.desk.save(self)

    def observe(self, event: ev.Event) -> None:
        if self.ended_at:
            return
        if isinstance(event, ev.CallerPresent):
            self.change(phase="listening", summary_code="greeting")
        elif isinstance(event, ev.IntentClassified) and event.intent != "unknown" and self.priority == 0:
            if event.intent != "emergency":
                self.change(intent=event.intent)
        elif isinstance(event, ev.BotStartedSpeaking) and self.operator is None:
            self.change(phase="ai_speaking")
        elif isinstance(event, ev.BotStoppedSpeaking) and self.operator is None and self.phase == "ai_speaking":
            self.change(phase="waiting_for_staff" if self.priority else "listening")
        elif isinstance(event, ev.FinalTranscript) and self.operator is None and self.priority == 0:
            self.change(phase="thinking", summary_code="working")
        elif isinstance(event, ev.ToolCompleted):
            if event.name == "verify_identity":
                name = event.result.get("name")
                self.patient_name = name[:100] if event.ok and isinstance(name, str) else None
                self.desk.notify()
            if self.priority == 0:
                self.change(summary_code=TOOL_SUMMARY.get(event.name, "working") if event.ok else "tool_needs_retry")

    def escalate(self, *, emergency: bool) -> None:
        next_priority = 2 if emergency else 1
        if next_priority <= self.priority:
            return
        self.change(
            priority=next_priority, acknowledged=False,
            summary_code="emergency_detected" if emergency else "staff_requested",
            **({"intent": "emergency"} if emergency else {}),
        )

    def waiting(self) -> None:
        if self.operator is None:
            self.change(phase="waiting_for_staff")

    def end(self) -> None:
        if self.ended_at:
            return
        self.change(phase="ended", ended_at=timestamp())
        self.broadcast({"type": "ended"})

    def broadcast(self, item: bytes | dict) -> None:
        for queue in self.listeners:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(item)

    def audio(self, track: int, pcm: bytes) -> None:
        if self.listeners and not self.ended_at and 0 < len(pcm) <= 8192 and len(pcm) % 2 == 0:
            self.broadcast(bytes((track,)) + pcm)

    async def take_over(self, ws: web.WebSocketResponse) -> None:
        async with self.control_lock:
            if self.ended_at or self.set_staff is None:
                raise ValueError("This call is no longer available.")
            if self.operator is not None:
                if self.operator is ws:
                    return
                raise ValueError("A supervisor is already speaking with the caller.")
            self.operator = ws
            try:
                await self.set_staff(True)
            except BaseException:
                self.operator = None
                raise
            self.change(phase="staff_connected", acknowledged=bool(self.priority) or self.acknowledged)


    async def release(self, ws: web.WebSocketResponse) -> None:
        async with self.control_lock:
            if self.operator is not ws:
                return
            self.operator = None
            if self.ended_at or self.set_staff is None:
                return
            await self.set_staff(False)
            self.change(phase="waiting_for_staff" if self.priority else "listening")


class SupervisorDesk:
    def __init__(self, gateway_url: str, code_path: Path) -> None:
        self.code = supervisor_code(code_path)
        token = tenant.sahay_gateway_token(gateway_url)
        self.gateway = httpx.AsyncClient(
            base_url=gateway_url.rstrip("/"), timeout=5,
            headers={"Authorization": f"Bearer {token}"} if token else {},
        ) if token else None
        self.calls: dict[str, LiveCall] = {}
        self.pending: dict[str, dict] = {}
        self.sync_task: asyncio.Task | None = None
        self.preview_task: asyncio.Task | None = None
        self.appointment_email_task: asyncio.Task | None = None
        self.boards: set[asyncio.Event] = set()
        self.sessions: dict[str, float] = {}
        self.sockets: dict[str, set[web.WebSocketResponse]] = {}

    def add_call(self, call_id: str) -> LiveCall:
        call = self.calls[call_id] = LiveCall(self, call_id)
        call.revision = 1
        self.save(call)
        recent_done = [key for key, row in self.calls.items() if row.ended_at]
        for key in recent_done[:-50]:
            self.calls.pop(key)
        return call

    def notify(self) -> None:
        for signal in self.boards:
            signal.set()

    def save(self, call: LiveCall) -> None:
        self.notify()
        if self.gateway:
            self.pending[call.call_id] = call.record()
            if self.sync_task is None or self.sync_task.done():
                self.sync_task = asyncio.create_task(self._sync_calls(), name="supervisor-supabase-events")

    async def _sync_calls(self) -> None:
        assert self.gateway
        while self.pending:
            call_id = next(iter(self.pending))
            row = self.pending.pop(call_id)
            try:
                response = await self.gateway.post("/supervisor-call", json=row)
                response.raise_for_status()
            except httpx.HTTPError:
                self.pending.setdefault(call_id, row)
                await asyncio.sleep(2)

    @staticmethod
    def _origin(request: web.Request) -> None:
        if request.headers.get("Origin") != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden(text="The console requires a same-origin request.")

    @staticmethod
    def _local(request: web.Request) -> None:
        host = urlsplit("//" + request.host).hostname
        if (host not in {"localhost", "127.0.0.1", "::1"} or not request.remote
                or not ipaddress.ip_address(request.remote).is_loopback):
            raise web.HTTPForbidden(text="The supervisor desk is available on this workstation.")

    def _session(self, request: web.Request) -> str:
        self._local(request)
        token = request.cookies.get(COOKIE, "")
        if self.sessions.get(token, 0) <= time.monotonic():
            self.sessions.pop(token, None)
            raise web.HTTPUnauthorized(text="Open the supervisor dashboard to start a local session.")
        return token

    def _ensure_session(self, request: web.Request, response: web.StreamResponse) -> None:
        now = time.monotonic()
        token = request.cookies.get(COOKIE, "")
        if self.sessions.get(token, 0) > now:
            return
        self.sessions = {token: expiry for token, expiry in self.sessions.items() if expiry > now}
        session = secrets.token_urlsafe(32)
        self.sessions[session] = now + SESSION_SECONDS
        response.set_cookie(COOKIE, session, max_age=SESSION_SECONDS, secure=request.secure,
                            httponly=True, samesite="Strict", path="/supervisor")

    async def page(self, request: web.Request) -> web.FileResponse:
        self._local(request)
        response = web.FileResponse(UI_DIR / "index.html", headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "frame-ancestors 'none'",
        })
        self._ensure_session(request, response)
        return response

    async def sign_in(self, request: web.Request) -> web.Response:
        self._local(request)
        self._origin(request)
        response = web.json_response({"signed_in": True}, headers={"Cache-Control": "no-store"})
        self._ensure_session(request, response)
        return response

    async def sign_out(self, request: web.Request) -> web.Response:
        self._origin(request)
        token = self._session(request)
        self.sessions.pop(token, None)
        await asyncio.gather(*(socket.close() for socket in list(self.sockets.get(token, set()))))
        response = web.json_response({"signed_in": False}, headers={"Cache-Control": "no-store"})
        response.del_cookie(COOKIE, path="/supervisor")
        return response

    @contextlib.asynccontextmanager
    async def socket(self, request: web.Request, *, max_msg_size: int = 4096):
        self._origin(request)
        token = self._session(request)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=max_msg_size)
        await ws.prepare(request)
        connections = self.sockets.setdefault(token, set())
        connections.add(ws)
        try:
            yield ws
        finally:
            connections.discard(ws)
            if not connections:
                self.sockets.pop(token, None)
            await ws.close()

    async def hospital(self, request: web.Request) -> web.Response:
        self._session(request)
        if not self.gateway:
            raise web.HTTPServiceUnavailable(text="The Supabase hospital connection is missing.")
        try:
            params = {"date": request.query["date"]} if "date" in request.query else None
            response = await self.gateway.get("/supervisor-snapshot", params=params)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise web.HTTPServiceUnavailable(text="Supabase is temporarily unavailable.") from None
        data["latin_names"] = snapshot_name_labels(data)
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def staff_edit(self, request: web.Request) -> web.Response:
        self._session(request)
        operation = request.match_info["operation"]
        if request.method == "GET":
            if operation not in {"overview", "record", "read_upload", "read_report", "demo_preferences", "demo_previews", "report_requests", "report_email",
                                 "knowledge_list", "knowledge_detail", "knowledge_read", "appointment_email", "patient_journey"}:
                raise web.HTTPNotFound()
            data = {key: request.query[key] for key in ("entity", "target", "id", "patient_code") if key in request.query}
        else:
            self._origin(request)
            if operation not in {"stage", "discard", "publish", "withdraw", "upload", "demo_preference", "review_report_request", "issue_report_pickup", "update_report_email", "check_report_gmail",
                                 "knowledge_upload", "knowledge_publish", "knowledge_unpublish", "knowledge_test",
                                 "update_appointment_email", "patient_journey_save", "book_follow_up", "clear_appointments"}:
                raise web.HTTPNotFound()
            if operation == "knowledge_upload":
                try:
                    form = await request.multipart()
                    uploaded = await form.next()
                    if uploaded is None or uploaded.name != "file" or not uploaded.filename:
                        raise ValueError("Choose a hospital data file.")
                    raw = bytearray()
                    while chunk := await uploaded.read_chunk():
                        raw.extend(chunk)
                        if len(raw) > MAX_DOCUMENT_BYTES:
                            raise ValueError("Choose a file up to 4 MB.")
                    if not raw:
                        raise ValueError("Choose a file that is not empty.")
                    mime_type, extracted = await asyncio.to_thread(extract_hospital_data, bytes(raw), uploaded.filename)
                    data = {"file_name": uploaded.filename, "mime_type": mime_type, "text": extracted,
                            "data": base64.b64encode(raw).decode()}
                except (ValueError, UnicodeError) as exc:
                    return web.json_response({"detail": str(exc)}, status=400)
            elif operation == "upload":
                try:
                    form = await request.multipart()
                    patient = await form.next()
                    if patient is None or patient.name != "patient_code":
                        raise ValueError("Select a patient.")
                    patient_data = await patient.read_chunk(128)
                    if not patient.at_eof():
                        raise ValueError("Invalid patient reference.")
                    uploaded = await form.next()
                    if uploaded is None or uploaded.name != "file" or not uploaded.filename:
                        raise ValueError("Choose a document.")
                    content = bytearray()
                    while chunk := await uploaded.read_chunk():
                        content.extend(chunk)
                        if len(content) > MAX_DOCUMENT_BYTES:
                            raise ValueError("Choose a document up to 4 MB.")
                    raw = bytes(content)
                    mime_type = document_type(raw)
                    fields = await asyncio.to_thread(extract_document, raw, mime_type)
                    data = {"patient_code": patient_data.decode(), "file_name": uploaded.filename,
                            "mime_type": mime_type, "data": base64.b64encode(raw).decode(), "fields": fields}
                except (ValueError, UnicodeError) as exc:
                    return web.json_response({"detail": str(exc)}, status=400)
            else:
                try:
                    data = await request.json()
                except (ValueError, TypeError):
                    raise web.HTTPBadRequest(text="Invalid edit request.") from None
                if not isinstance(data, dict):
                    raise web.HTTPBadRequest(text="Invalid edit request.")
        if not self.gateway:
            raise web.HTTPServiceUnavailable(text="The hospital twin is unavailable.")
        try:
            response = await self.gateway.post(f"/staff-{operation}", json=data, timeout=22,
                                               headers={"X-Sahay-Staff": staff_token(self.code)})
        except httpx.HTTPError:
            raise web.HTTPServiceUnavailable(text="The hospital twin is unavailable.") from None
        if response.is_success and operation in {"read_upload", "read_report", "knowledge_read"}:
            return web.Response(body=response.content, headers={
                "Content-Type": response.headers["content-type"],
                "Content-Disposition": response.headers.get("content-disposition", "inline"),
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            })
        return web.Response(body=response.content, status=response.status_code,
                            content_type="application/json", headers={"Cache-Control": "no-store"})

    async def report_pickup(self, request: web.Request) -> web.StreamResponse:
        self._local(request)
        if request.method == "GET":
            return web.FileResponse(UI_DIR / "report_pickup.html", headers={"Cache-Control": "no-store"})
        self._origin(request)
        form = await request.post()
        code = form.get("code", "")
        if not isinstance(code, str) or len(code.strip()) != 40:
            raise web.HTTPNotFound(text="This pickup code is unavailable. Check the code or contact reception.")
        if not self.gateway:
            raise web.HTTPServiceUnavailable(text="Report pickup is temporarily unavailable.")
        try:
            response = await self.gateway.post("/report-pickup", json={"code": code.strip()}, timeout=22)
        except httpx.HTTPError:
            raise web.HTTPServiceUnavailable(text="Report pickup is temporarily unavailable.") from None
        if response.status_code == 404:
            raise web.HTTPNotFound(text="This pickup code is unavailable. Check the code or contact reception.")
        if not response.is_success:
            raise web.HTTPServiceUnavailable(text="Report pickup is temporarily unavailable.")
        return web.Response(body=response.content, headers={
            "Content-Type": response.headers["content-type"],
            "Content-Disposition": response.headers["content-disposition"],
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        })

    async def live(self, request: web.Request) -> web.WebSocketResponse:
        async with self.socket(request) as ws:
            signal = asyncio.Event()
            self.boards.add(signal)

            async def publish() -> None:
                while True:
                    signal.clear()
                    await ws.send_json({"type": "calls", "calls": [c.view() for c in self.calls.values()]})
                    await signal.wait()

            sender = asyncio.create_task(publish())
            try:
                async for _ in ws:
                    pass
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                self.boards.discard(signal)
        return ws

    async def acknowledge(self, request: web.Request) -> web.Response:
        self._origin(request)
        self._session(request)
        call = self.calls.get(request.match_info["call_id"])
        if call is None or call.ended_at:
            raise web.HTTPNotFound(text="This call has ended.")
        call.change(acknowledged=True)
        return web.json_response(call.view(), headers={"Cache-Control": "no-store"})

    async def monitor(self, request: web.Request) -> web.WebSocketResponse:
        self._session(request)
        call = self.calls.get(request.match_info["call_id"])
        if call is None or call.ended_at:
            raise web.HTTPNotFound(text="This call has ended.")
        async with self.socket(request, max_msg_size=8192) as ws:
            queue: asyncio.Queue = asyncio.Queue(maxsize=48)
            call.listeners.add(queue)
            self.notify()
            await ws.send_json({"type": "listening"})

            async def publish_audio() -> None:
                while True:
                    item = await queue.get()
                    if isinstance(item, bytes):
                        await ws.send_bytes(item)
                    else:
                        await ws.send_json(item)
                        if item.get("type") == "ended":
                            await ws.close()
                            return

            sender = asyncio.create_task(publish_audio())
            allowance = 12000.0
            last_frame = time.monotonic()
            try:
                async for msg in ws:
                    if msg.type == WSMsgType.TEXT:
                        try:
                            action = json.loads(msg.data).get("type")
                            if action == "takeover":
                                await call.take_over(ws)
                                await ws.send_json({"type": "staff_connected"})
                            elif action == "release":
                                await call.release(ws)
                                await ws.send_json({"type": "listening"})
                        except (ValueError, AttributeError) as exc:
                            await ws.send_json({"type": "error", "message": str(exc)})
                    elif msg.type == WSMsgType.BINARY and call.operator is ws and call.staff_audio:
                        now = time.monotonic()
                        allowance = min(12000, allowance + (now - last_frame) * 56000)
                        last_frame = now
                        size = len(msg.data)
                        if 0 < size <= min(4096, allowance) and size % 2 == 0:
                            allowance -= size
                            await call.staff_audio(msg.data)
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                call.listeners.discard(queue)
                try:
                    await call.release(ws)
                finally:
                    self.notify()
        return ws

    async def _run_demo_previews(self) -> None:
        assert self.gateway is not None
        headers = {"X-Sahay-Staff": staff_token(self.code)}
        while True:
            try:
                result = await self.gateway.post("/staff-run_demo_previews", json={}, headers=headers)
                result.raise_for_status()
            except httpx.HTTPError:
                await asyncio.sleep(20)
            else:
                await asyncio.sleep(6)

    async def _run_appointment_email(self) -> None:
        assert self.gateway is not None
        headers = {"X-Sahay-Staff": staff_token(self.code)}
        while True:
            try:
                response = await self.gateway.post("/staff-run_appointment_email", json={}, headers=headers, timeout=18)
                response.raise_for_status()
                delay = 1 if response.json().get("processed") else 5
            except (httpx.HTTPError, ValueError):
                delay = 20
            await asyncio.sleep(delay)

    async def start(self, _app: web.Application) -> None:
        if self.gateway:
            self.preview_task = asyncio.create_task(self._run_demo_previews(), name="supervisor-demo-notifications")
            self.appointment_email_task = asyncio.create_task(self._run_appointment_email(), name="supervisor-appointment-email")

    async def cleanup(self, _app: web.Application) -> None:
        tasks = [task for task in (self.sync_task, self.preview_task, self.appointment_email_task) if task and not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.gateway:
            await self.gateway.aclose()

    def install(self, app: web.Application) -> None:
        app["supervisor"] = self
        app.router.add_get("/supervisor", self.page)
        app.router.add_get("/supervisor/dashboard", self.page)
        app.router.add_get("/report-pickup", self.report_pickup)
        app.router.add_post("/report-pickup", self.report_pickup)
        app.router.add_static("/supervisor/assets", UI_DIR, show_index=False)
        app.router.add_post("/supervisor/api/session", self.sign_in)
        app.router.add_delete("/supervisor/api/session", self.sign_out)
        app.router.add_get("/supervisor/api/hospital", self.hospital)
        app.router.add_get("/supervisor/api/live", self.live)
        app.router.add_get("/supervisor/api/edit/{operation}", self.staff_edit)
        app.router.add_post("/supervisor/api/edit/{operation}", self.staff_edit)
        app.router.add_post("/supervisor/api/calls/{call_id}/acknowledge", self.acknowledge)
        app.router.add_get("/supervisor/api/calls/{call_id}/audio", self.monitor)
        app.on_startup.append(self.start)
        app.on_cleanup.append(self.cleanup)
