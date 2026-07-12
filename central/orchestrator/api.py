"""REST API over the sqlite task store (stdlib http.server only).

Lets a REMOTE worker machine claim/update/complete tasks over HTTP while the
sqlite file (and this process) stay on the CENTRAL machine. No Flask/FastAPI.

Endpoints
  GET   /health                     -> 200 {"ok": true}          (NO auth)
  POST  /tasks                       -> 201 create task
  GET   /tasks?status=&kind=         -> 200 list tasks
  GET   /tasks/{id}                  -> 200 task | 404
  POST  /tasks/claim {kind, agent}   -> 200 claimed task | 204 none
  PATCH /tasks/{id} {fields}         -> 200 updated task | 404
  POST  /tasks/{id}/complete
        {status, branch, notes}      -> 200 task | 404

Auth: every route EXCEPT /health requires header ``X-Orch-Token`` equal to env
``ORCH_API_TOKEN``; otherwise 401.

Bind: ``ORCH_API_HOST`` / ``ORCH_API_PORT`` (default 127.0.0.1:8790).

Run:  ORCH_API_TOKEN=secret python3 -m orchestrator.api
"""

from __future__ import annotations

import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, unquote

from orchestrator import taskdb
from orchestrator import chatdb, chat_responder, agents_bridge, logsvc, config as orchconfig
from orchestrator import relay
import base64
import mimetypes

_ID_RE = re.compile(r"^t?[A-Za-z0-9_-]+$")


def _token() -> str:
    return os.getenv("ORCH_API_TOKEN", "")


def _invalid_new_task(title: str, detail: str, kind: str) -> Optional[str]:
    """Return a human reason if a NEW task fails the template, else None. Delegates
    to the ONE canonical validator in taskdb so CLI + API can never diverge (the API
    used to have a weaker 120-char check that let thin client-finder tasks through)."""
    try:
        taskdb.validate_new_task(title or "", detail or "", kind or "fix")
        return None
    except taskdb.ThinTaskError as e:
        return str(e)


class Handler(BaseHTTPRequestHandler):
    server_version = "OrchTaskAPI/1.0"

    # -- helpers ---------------------------------------------------------------
    def _send(self, code: int, payload=None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _send_binary(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _serve_log_stream(self, name: str) -> None:
        """Server-Sent-Events tail -f for a log. Ends cleanly on disconnect."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")  # disable proxy buffering
        self.end_headers()
        deadline = time.time() + 600  # cap a stream at 10 min
        stopped = {"v": False}

        def should_stop() -> bool:
            return stopped["v"] or time.time() > deadline

        gen = logsvc.stream_lines(name, should_stop)
        try:
            self.wfile.write(b": stream open\n\n")
            self.wfile.flush()
            for line in gen:
                if line == "\0heartbeat":
                    self.wfile.write(b": hb\n\n")
                else:
                    payload = "data: " + line.replace("\r", "") + "\n\n"
                    self.wfile.write(payload.encode("utf-8", "replace"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # client went away
        finally:
            stopped["v"] = True
            try:
                gen.close()
            except Exception:
                pass

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _authed(self) -> bool:
        token = _token()
        # No token configured -> every protected route is locked out.
        if not token:
            return False
        return self.headers.get("X-Orch-Token", "") == token

    def _guard(self) -> bool:
        """Return True if the request may proceed; else emit 401 and return False."""
        if self._authed():
            return True
        self._send(401, {"error": "unauthorized", "detail": "missing/invalid X-Orch-Token"})
        return False

    def log_message(self, fmt, *args):  # quieter logging
        pass

    # -- routing ---------------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/health":
            self._send(200, {"ok": True, "service": "orch-task-api",
                             "db": os.path.basename(taskdb.db_path())})
            return
        if not self._guard():
            return

        if path == "/tasks":
            q = parse_qs(parsed.query)
            status = q.get("status", [None])[0]
            kind = q.get("kind", [None])[0]
            self._send(200, {"tasks": taskdb.list(status=status, kind=kind)})
            return

        m = re.fullmatch(r"/tasks/([^/]+)", path)
        if m:
            task = taskdb.get(m.group(1))
            if task is None:
                self._send(404, {"error": "not_found", "id": m.group(1)})
            else:
                self._send(200, task)
            return

        # ---- chat routes -----------------------------------------------------
        if path == "/chats":
            self._send(200, {"chats": chatdb.list_chats()})
            return

        m = re.fullmatch(r"/chats/([0-9]+)/messages", path)
        if m:
            cid = int(m.group(1))
            if chatdb.get_chat(cid) is None:
                self._send(404, {"error": "not_found", "id": cid})
                return
            q = parse_qs(parsed.query)
            try:
                limit = int(q.get("limit", ["10"])[0] or 10)
            except ValueError:
                limit = 10
            before_raw = q.get("before", [None])[0]
            try:
                before = int(before_raw) if before_raw else None
            except ValueError:
                before = None
            page = chatdb.get_messages_page(cid, limit=limit, before=before)
            self._send(200, {
                "messages": page["messages"],
                "has_more": page["has_more"],
                "active_context_chars": chatdb.active_context_chars(cid),
                "cap": chatdb.CONTEXT_CHAR_CAP,
            })
            return

        # Serve an uploaded file (image thumbnails in the chat).
        m = re.fullmatch(r"/chats/([0-9]+)/uploads/([^/]+)", path)
        if m:
            cid, name = int(m.group(1)), m.group(2)
            p = chatdb.upload_path(cid, name)
            if not p:
                self._send(404, {"error": "not_found", "file": name})
                return
            ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
            try:
                with open(p, "rb") as fh:
                    self._send_binary(200, fh.read(), ctype)
            except OSError:
                self._send(404, {"error": "not_found", "file": name})
            return

        # Chat targets: the synthetic orchestrator (coordinator) + live agents.
        if path == "/agents":
            self._send(200, {"agents": agents_bridge.list_targets()})
            return

        # Monitoring view: EVERY agent across the fleet — central's live tmux
        # agents (machine='central') + remote worker agents derived from the
        # shared task DB (machine=<worker id>). Read-only (not chat targets).
        if path == "/agents/all":
            self._send(200, {"agents": agents_bridge.list_all_agents()})
            return

        # ---- remote-control relay --------------------------------------------
        # A worker polls for commands central queued for it (spin/pause/kill/chat).
        m = re.fullmatch(r"/workers/([A-Za-z0-9_-]+)/commands/pending", path)
        if m:
            self._send(200, {"commands": relay.pending(m.group(1))})
            return
        # The UI polls a single command for its result (e.g. a chat reply).
        m = re.fullmatch(r"/workers/commands/([0-9]+)", path)
        if m:
            cmd = relay.get(int(m.group(1)))
            self._send(200, cmd) if cmd else self._send(404, {"error": "not_found"})
            return
        # Recent command history for a worker (for the UI).
        m = re.fullmatch(r"/workers/([A-Za-z0-9_-]+)/commands", path)
        if m:
            self._send(200, {"commands": relay.recent(m.group(1))})
            return

        # ---- settings --------------------------------------------------------
        if path == "/settings":
            self._send(200, {"settings": orchconfig.registry()})
            return

        # ---- logs ------------------------------------------------------------
        if path == "/logs":
            self._send(200, {"logs": logsvc.list_logs()})
            return

        m = re.fullmatch(r"/logs/(.+)/stream", path)
        if m:
            name = unquote(m.group(1))
            if not logsvc.is_valid_log(name):
                self._send(404, {"error": "not_found", "log": name})
                return
            self._serve_log_stream(name)
            return

        m = re.fullmatch(r"/logs/([^/]+)", path)
        if m:
            name = unquote(m.group(1))
            q = parse_qs(parsed.query)
            try:
                tail = int(q.get("tail", ["500"])[0] or 500)
            except ValueError:
                tail = 500
            search = q.get("q", [None])[0]
            download = q.get("download", ["0"])[0] in ("1", "true", "yes")
            # Windowed JSON mode (the viewer: open at last N + scroll-up paging).
            if q.get("json", ["0"])[0] in ("1", "true", "yes"):
                try:
                    before = int(q.get("before", ["0"])[0] or 0)
                except ValueError:
                    before = 0
                win = logsvc.read_log_window(name, limit=tail, before=before, q=search)
                if win is None:
                    self._send(404, {"error": "not_found", "log": name})
                    return
                self._send(200, win)
                return
            text = logsvc.read_log(name, tail=tail, q=search)
            if text is None:
                self._send(404, {"error": "not_found", "log": name})
                return
            body = text.encode("utf-8", "replace")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            if download:
                dl = os.path.basename(name) or name
                self.send_header("Content-Disposition", f'attachment; filename="{dl}.txt"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)
            return

        self._send(404, {"error": "not_found", "path": path})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._guard():
            return
        body = self._read_json()

        if path == "/tasks/scan-failed":
            # Classify failed/abandoned tasks (derive substatus + summary from their
            # logs) so the queue shows WHY each is stuck. {all:true} re-scans all;
            # default only fills in tasks missing a substatus. Powers the /remote
            # "Scan failed" button.
            try:
                from orchestrator.classify import scan
                res = scan(only_missing=not bool(body.get("all")))
                self._send(200, {"ok": True, **res})
            except Exception as exc:
                self._send(500, {"error": "scan_error", "detail": str(exc)})
            return

        if path == "/tasks":
            title = body.get("title")
            if not title:
                self._send(400, {"error": "bad_request", "detail": "title required"})
                return
            # Enforce the fix-task TEMPLATE on the API path too (the CLI already does
            # via tasks._validate_fix_detail). Without this, anything POSTing to the
            # API — client finders, scripts — could file a thin, step-less task.
            # Synonym-aware so it accepts both the CLI template (REPRO/EXPECTED/…) and
            # the finder template (STEPS TO REPRODUCE / WHAT SHOULD HAPPEN / …).
            bad = _invalid_new_task(title, body.get("detail", ""), body.get("kind", "fix"))
            if bad:
                self._send(400, {"error": "thin_task", "detail": bad})
                return
            # Dedup: if an OPEN task already covers this bug, return it instead of
            # filing a duplicate. Lets many finders (central scout + every client
            # slot) sweep in parallel without flooding the queue with the same bug.
            dup = taskdb.find_open_by_title(title)
            if dup is not None:
                self._send(200, {**dup, "deduped": True})
                return
            task = taskdb.create(
                title,
                detail=body.get("detail", ""),
                base=body.get("base", "vps-dev"),
                deadline_seconds=int(body.get("deadline_seconds", taskdb.TASK_DEADLINE_SECONDS)),
                priority=int(body.get("priority", 0)),
                kind=body.get("kind", "fix"),
                agent=body.get("agent"),
                branch=body.get("branch"),
                model=body.get("model"),
                parent_id=body.get("parent_id"),
            )
            self._send(201, task)
            return

        if path == "/tasks/claim":
            kind = body.get("kind", "fix")
            agent = body.get("agent")
            if not agent:
                self._send(400, {"error": "bad_request", "detail": "agent required"})
                return
            task = taskdb.claim_next(kind, agent)
            if task is None:
                self._send(204, None)  # queue empty for this kind
            else:
                self._send(200, task)
            return

        m = re.fullmatch(r"/tasks/([^/]+)/complete", path)
        if m:
            status = body.get("status")
            if status not in (taskdb.DONE, taskdb.FAILED, taskdb.ABANDONED,
                              taskdb.REVIEW):
                self._send(400, {"error": "bad_request",
                                 "detail": "status must be review|done|failed|abandoned"})
                return
            task = taskdb.complete(m.group(1), status,
                                   branch=body.get("branch"),
                                   notes=body.get("notes", ""))
            if task is None:
                self._send(404, {"error": "not_found", "id": m.group(1)})
            else:
                self._send(200, task)
            return

        # ---- chat routes -----------------------------------------------------
        if path == "/chats":
            title = (body.get("title") or "New chat")[:200]
            target = (body.get("target") or "")[:80]
            chat = chatdb.create_chat(title, target=target)
            self._send(201, chat)
            return

        m = re.fullmatch(r"/chats/([0-9]+)/messages", path)
        if m:
            cid = int(m.group(1))
            if chatdb.get_chat(cid) is None:
                self._send(404, {"error": "not_found", "id": cid})
                return
            text = (body.get("text") or "").strip()
            if not text:
                self._send(400, {"error": "bad_request", "detail": "text required"})
                return
            task_ids = body.get("task_ids") or []
            if not isinstance(task_ids, list):
                task_ids = []
            task_ids = [str(t) for t in task_ids][:50]
            attachments = body.get("attachments") or []
            if not isinstance(attachments, list):
                attachments = []
            attachments = [a for a in attachments if isinstance(a, dict)][:10]
            # Store the user message (cap enforced server-side in add_message).
            # This happens FIRST and unconditionally, so the operator's message is
            # never lost even if the responder below explodes.
            user_msg = chatdb.add_message(cid, "user", text, task_ids, attachments)
            # Run the claude responder synchronously and store the reply. A
            # responder crash must NEVER 500 the request (that made the UI drop
            # the user's message) — turn any failure into a visible reply instead.
            try:
                reply = chat_responder.respond(cid, text, task_ids, attachments)
            except Exception as exc:
                reply = (f"(the assistant crashed: {type(exc).__name__}: {exc}. "
                         "Your message was saved — try again, or ask something shorter.)")
            try:
                assistant_msg = chatdb.add_message(cid, "assistant", reply, task_ids)
            except Exception:
                assistant_msg = None
            # Fold any overflow (archived) messages into the rolling summary so
            # long chats retain their important earlier context.
            try:
                chat_responder.roll_summary(cid)
            except Exception:
                pass
            self._send(201, {
                "user": user_msg,
                "assistant": assistant_msg,
                "active_context_chars": chatdb.active_context_chars(cid),
                "cap": chatdb.CONTEXT_CHAR_CAP,
            })
            return

        # Upload a file/screenshot into a chat (base64 JSON payload).
        m = re.fullmatch(r"/chats/([0-9]+)/upload", path)
        if m:
            cid = int(m.group(1))
            if chatdb.get_chat(cid) is None:
                self._send(404, {"error": "not_found", "id": cid})
                return
            filename = body.get("filename") or "file"
            data_b64 = body.get("data_base64") or ""
            if "," in data_b64:  # tolerate a data: URL prefix
                data_b64 = data_b64.split(",", 1)[1]
            try:
                raw = base64.b64decode(data_b64, validate=False)
            except (ValueError, TypeError):
                raw = b""
            if not raw:
                self._send(400, {"error": "bad_request", "detail": "empty/invalid data_base64"})
                return
            ref = chatdb.save_upload(cid, filename, raw)
            self._send(201, {
                "name": ref["name"], "orig": ref["orig"], "size": ref["size"],
                "is_image": ref["is_image"],
                "url": f"/chats/{cid}/uploads/{ref['name']}",
            })
            return

        # ---- remote-control relay (POST) -------------------------------------
        # UI → enqueue a command for a worker (spin/pause/kill/resume/chat).
        m = re.fullmatch(r"/workers/([A-Za-z0-9_-]+)/commands", path)
        if m:
            kind = (body.get("kind") or "").strip()
            payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
            try:
                cmd = relay.enqueue(m.group(1), kind, payload)
            except ValueError as exc:
                self._send(400, {"error": "bad_command", "detail": str(exc)})
                return
            self._send(201, cmd)
            return
        # Worker → report a command's result.
        m = re.fullmatch(r"/workers/commands/([0-9]+)/result", path)
        if m:
            status = body.get("status") or "done"
            result = body.get("result") or ""
            cmd = relay.complete(int(m.group(1)), str(result), status=str(status))
            self._send(200, cmd) if cmd else self._send(404, {"error": "not_found"})
            return

        # A remote worker PUSHES its command log here so it shows on /remote.
        m = re.fullmatch(r"/logs/([^/]+)", path)
        if m:
            name = unquote(m.group(1))
            content = body.get("content")
            if not isinstance(content, str):
                self._send(400, {"error": "bad_request", "detail": "content (string) required"})
                return
            if logsvc.write_remote_log(name, content):
                self._send(201, {"ok": True, "name": name, "bytes": len(content)})
            else:
                self._send(400, {"error": "bad_log_name", "name": name})
            return

        # Spin a NEW agent — resource-gated (409 when overloaded / at cap).
        if path == "/agents":
            result = agents_bridge.spin_agent(
                name=body.get("name"), role=body.get("role", "fix"))
            if result.get("refused"):
                self._send(409, {"error": "insufficient resources", **{
                    k: result.get(k) for k in
                    ("load_ratio", "mem_mb", "active", "max", "overloaded", "at_cap",
                     "high_load_ratio", "min_mem_mb")}})
                return
            self._send(201, result)
            return

        # Stop an agent (fleet.stop, keep worktree) to free capacity.
        m = re.fullmatch(r"/agents/([A-Za-z0-9_-]+)/stop", path)
        if m:
            self._send(200, agents_bridge.stop_agent(m.group(1)))
            return

        # Inject a message straight into a LIVE agent's tmux session.
        # `:` allows a REMOTE target id "machine:agent" (e.g. "w2:emp-1001").
        m = re.fullmatch(r"/agents/([A-Za-z0-9_:-]+)/message", path)
        if m:
            agent_id = m.group(1)
            text = (body.get("text") or "").strip()
            if not text:
                self._send(400, {"error": "bad_request", "detail": "text required"})
                return
            chat_id = body.get("chat_id")
            if ":" in agent_id:
                # REMOTE agent: route through the relay (central can't reach the
                # client's tmux). Enqueue a chat command, then WAIT for the worker
                # to poll it, inject, and report back (bounded).
                machine, local = agent_id.split(":", 1)
                cmd = relay.enqueue(machine, "chat", {"agent": local, "text": text})
                deadline = time.time() + 90
                res = None
                while time.time() < deadline:
                    c = relay.get(cmd["id"])
                    if c and c.get("status") in ("done", "error"):
                        res = c
                        break
                    time.sleep(1.5)
                if res is None:
                    agent_text = (f"(no reply from {machine} within 90s — the client may be "
                                  "offline, busy, or running an old worker without the command relay)")
                    ok = False
                else:
                    agent_text = res.get("result") or "(empty reply)"
                    ok = res.get("status") == "done"
            else:
                result = agents_bridge.send_to_agent(agent_id, text)
                agent_text = (result.get("output")
                              or (f"({result.get('error')})" if result.get("error")
                                  else "(no pane output captured)"))
                ok = bool(result.get("ok"))
            user_msg = agent_msg = None
            if isinstance(chat_id, int) and chatdb.get_chat(chat_id) is not None:
                user_msg = chatdb.add_message(chat_id, "user", text, [f"@{agent_id}"])
                agent_msg = chatdb.add_message(chat_id, "agent", agent_text, [f"@{agent_id}"])
            self._send(200 if ok else 502, {
                "ok": ok,
                "agent": agent_id,
                "output": agent_text if ok else None,
                "error": None if ok else agent_text,
                "user": user_msg,
                "agent_message": agent_msg,
            })
            return

        self._send(404, {"error": "not_found", "path": path})

    def do_DELETE(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._guard():
            return
        m = re.fullmatch(r"/chats/([0-9]+)", path)
        if m:
            cid = int(m.group(1))
            ok = chatdb.delete_chat(cid)
            if ok:
                self._send(200, {"ok": True, "deleted": cid})
            else:
                self._send(404, {"error": "not_found", "id": cid})
            return
        self._send(404, {"error": "not_found", "path": path})

    def do_PATCH(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._guard():
            return

        # Update orchestrator settings (validated + written to config.json).
        if path == "/settings":
            body = self._read_json()
            if not isinstance(body, dict) or not body:
                self._send(400, {"error": "bad_request", "detail": "expected {key: value, ...}"})
                return
            try:
                orchconfig.set_many(body)
            except orchconfig.SettingError as exc:
                self._send(400, {"error": "invalid_setting", "detail": str(exc)})
                return
            self._send(200, {"ok": True, "settings": orchconfig.registry()})
            return

        # Rename (display label only) a live agent — never touches tmux/worktree.
        # id may contain ':' (client agents are 'w2:node1'), so allow it.
        m = re.fullmatch(r"/agents/([A-Za-z0-9_:-]+)", path)
        if m:
            aid = m.group(1)
            body = self._read_json()
            # Per-agent model/effort OVERRIDE. A ':' id (e.g. 'w2:emp-1001') is a
            # CLIENT agent -> push via the relay 'set_model' command it polls; a bare
            # id is a CENTRAL agent -> store it where central dispatch reads it.
            if "model" in body or "effort" in body:
                model = (body.get("model") or "").strip()
                effort = (body.get("effort") or "").strip()
                if ":" in aid:
                    worker_id, agent = aid.split(":", 1)
                    try:
                        from orchestrator import relay
                        relay.enqueue(worker_id, "set_model",
                                      {"agent": agent, "model": model, "effort": effort})
                    except Exception as exc:
                        self._send(500, {"error": "relay_failed", "detail": str(exc)})
                        return
                else:
                    agents_bridge.set_agent_model(aid, model, effort)
                self._send(200, {"ok": True, "agent": aid, "model": model, "effort": effort})
                return
            # Rename (display label only) — never touches tmux/worktree.
            label = (body.get("label") or "").strip()
            agents_bridge.set_label(aid, label)
            self._send(200, {"ok": True, "agent": aid, "label": label})
            return

        # Rename a chat.
        m = re.fullmatch(r"/chats/([0-9]+)", path)
        if m:
            cid = int(m.group(1))
            title = (self._read_json().get("title") or "").strip()
            if not title:
                self._send(400, {"error": "bad_request", "detail": "title required"})
                return
            chat = chatdb.rename_chat(cid, title)
            if chat is None:
                self._send(404, {"error": "not_found", "id": cid})
            else:
                self._send(200, chat)
            return

        m = re.fullmatch(r"/tasks/([^/]+)", path)
        if not m:
            self._send(404, {"error": "not_found", "path": path})
            return
        body = self._read_json()
        event = body.pop("event", "patched")
        tid = m.group(1)
        # Re-validate if this PATCH changes detail or flips kind — so a validated
        # task can't be rewritten into a thin/fake one, nor a discover silently
        # promoted to an un-validated fix (closes the post-create edit bypass).
        if "detail" in body or "kind" in body:
            cur = taskdb.get(tid) or {}
            reason = _invalid_new_task(
                body.get("title", cur.get("title", "")),
                body.get("detail", cur.get("detail", "")),
                body.get("kind", cur.get("kind", "fix")))
            if reason:
                self._send(400, {"error": "thin_task", "detail": reason})
                return
        task = taskdb.update(tid, event=event, **body)
        if task is None:
            self._send(404, {"error": "not_found", "id": m.group(1)})
        else:
            self._send(200, task)


def serve() -> None:
    host = os.getenv("ORCH_API_HOST", "127.0.0.1")
    port = int(os.getenv("ORCH_API_PORT", "8790"))
    taskdb.init_db()
    chatdb.init_db()
    relay.init_db()
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"orch task api listening on http://{host}:{port} (db={taskdb.db_path()})",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    serve()
