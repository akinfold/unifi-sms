"""Bounded JSON audit logs with private values protected before serialization."""

import contextvars
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import stat
import sys
import struct
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fcntl

STREAMS = ("access", "requests", "error")
RETENTION_SECONDS = 7 * 24 * 60 * 60
MAX_STREAM_BYTES = 64 * 1024 * 1024
SEGMENT_BYTES = 1024 * 1024
MAX_RECORD_BYTES = 32768
MAX_OBSERVED_BODY = 131072
MAX_LIST_ITEMS = 100  # The inbox supports batches of 100 archive IDs.
_current = contextvars.ContextVar("audit_request_id", default="")
_guard = threading.RLock()
_keys = {}
_identifier = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]{0,127}$")
_private = re.compile(r"password|passwd|secret|token|authorization|cookie|csrf|credential|private_key", re.I)
_numbers = set("status status_code duration_ms elapsed_ms count bytes size port exit_code slot timeout response_limit message_code transaction payload_bytes code attempt retry limit offset page per_page total segments storage_used storage_total pid content_length uploaded_bytes body_bytes line lineno retry_after interval_hours threshold probe_version service mode sim_operation file_id p1 p2 length".split())
_enums = set("protocol phase command_type storage charset service ims auth_method reason outcome operation channel logger level exception_type function filename route content_type body_state command event state result provider transport stream encoding integration status_name category status purpose security profile query_type command_mode enabled success failed available connected verified truncated".split())
_safe_enum = re.compile(r"^[A-Za-z0-9_./: <>*+()\[\]{}?=-]{1,160}$")


def _data_dir():
    try:
        from django.conf import settings
    except ImportError:
        settings = None
    if settings is not None and settings.configured:
        return Path(settings.DATA_DIR)
    return Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))


@contextmanager
def _directory():
    """Use a directory descriptor so managed paths cannot follow symlinks."""
    parent = _data_dir()
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.mkdir("logs", 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        directory = os.open("logs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(parent_fd)


def _open(directory, name, flags, mode=0o600):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=directory)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise OSError("Unsafe audit file")
    return fd


@contextmanager
def _locked():
    with _guard, _directory() as directory:
        fd = _open(directory, ".lock", os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield directory
        finally:
            os.close(fd)


def _key():
    location = str(_data_dir())
    if location in _keys:
        return _keys[location]
    with _locked() as directory:
        fd = _open(directory, ".hmac-key", os.O_CREAT | os.O_RDWR)
        try:
            value = os.read(fd, 33)
            if not value:
                value = os.urandom(32)
                os.write(fd, value)
                os.fsync(fd)
            if len(value) != 32:
                raise OSError("Invalid audit key")
            _keys[location] = value
            return value
        finally:
            os.close(fd)


def digest(value):
    """Return a stable keyed fingerprint, or a marker if storage is unavailable."""
    try:
        if isinstance(value, bytes):
            raw = value
        else:
            raw = json.dumps(value, sort_keys=True, ensure_ascii=True, default=lambda _: "<object>").encode()
        return "hmac-sha256:" + hmac.new(_key(), raw, hashlib.sha256).hexdigest()
    except Exception:
        return "<unavailable>"


def _exception(exc):
    frames = []
    seen = set()
    chain = []
    while exc is not None and id(exc) not in seen and len(chain) < 8:
        seen.add(id(exc))
        for frame in traceback.extract_tb(exc.__traceback__)[-24:]:
            frames.append({"filename": Path(frame.filename).name, "function": frame.name, "lineno": frame.lineno})
        chain.append({"type": type(exc).__name__, "frames": frames[-24:]})
        frames = []
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return chain


def _safe(value, name="", depth=0):
    if _private.search(name):
        return "<omitted>"
    if isinstance(value, BaseException):
        return _exception(value)
    if depth > 5:
        return digest(value)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and name in _numbers and (not isinstance(value, float) or math.isfinite(value)):
        return value
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:64]:
            key = str(key)
            safe_key = key if _identifier.fullmatch(key) else digest(key)
            result[safe_key] = _safe(item, key, depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_safe(item, name, depth + 1) for item in value[:MAX_LIST_ITEMS]]
    if isinstance(value, str):
        if _parameter_plain(name, value):
            return value
        if re.fullmatch(r"hmac-sha256:[a-f0-9]{64}", value):
            return value
        if name in _enums and _safe_enum.fullmatch(value):
            return value
        if name in _numbers and re.fullmatch(r"-?\d{1,12}(?:\.\d{1,6})?", value):
            return value
    return digest(value)


def sanitize(fields):
    """Protect values recursively. Treat unknown names as private."""
    return _safe(fields)


def current_id():
    return _current.get()


@contextmanager
def independent_jobs():
    """Give each worker job its own ID, even inside a long-running CLI command."""
    token = _current.set("")
    try:
        yield
    finally:
        _current.reset(token)


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _names(directory, stream):
    archives = sorted(name for name in os.listdir(directory)
                      if re.fullmatch(re.escape(stream) + r"\.[a-f0-9]{32}\.log", name))
    return archives + [stream + ".log"]


def _replace(directory, name, data):
    temporary = ".rewrite"
    # A previous process may have stopped between writing and renaming.
    try:
        stale = _open(directory, temporary, os.O_RDONLY)
    except FileNotFoundError:
        pass
    else:
        os.close(stale)
        os.unlink(temporary, dir_fd=directory)
    fd = _open(directory, temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _contents(fd, size):
    chunks = []
    remaining = size
    while remaining and (chunk := os.read(fd, min(65536, remaining))):
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _prune(directory, stream, incoming=0):
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=RETENTION_SECONDS)).isoformat(timespec="microseconds").replace("+00:00", "Z")
    files = []
    check_expiry = True
    for name in _names(directory, stream):
        try:
            fd = _open(directory, name, os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            size = os.fstat(fd).st_size
            expired = False
            if check_expiry:
                first = os.read(fd, MAX_RECORD_BYTES).split(b"\n", 1)[0]
                try:
                    expired = json.loads(first)["timestamp"] < cutoff
                except (ValueError, KeyError, TypeError):
                    expired = bool(size)
                if not expired:
                    check_expiry = False
            if expired:
                os.lseek(fd, 0, os.SEEK_SET)
                data = _contents(fd, min(size, SEGMENT_BYTES))
                kept = []
                for line in data.splitlines(keepends=True):
                    try:
                        if json.loads(line)["timestamp"] >= cutoff:
                            kept.append(line)
                    except (ValueError, KeyError, TypeError):
                        pass
                data = b"".join(kept)
                if data:
                    _replace(directory, name, data)
                    size = len(data)
                else:
                    os.unlink(name, dir_fd=directory)
                    continue
            files.append((name, size))
        finally:
            os.close(fd)
    total = sum(size for _, size in files)
    for name, size in files:
        if total + incoming <= MAX_STREAM_BYTES:
            break
        os.unlink(name, dir_fd=directory)
        total -= size


def sweep():
    """Remove records older than seven days and enforce each stream's size cap."""
    try:
        with _locked() as directory:
            for stream in STREAMS:
                _prune(directory, stream)
    except Exception:
        pass


def _sequence(directory):
    fd = _open(directory, ".sequence", os.O_CREAT | os.O_RDWR)
    try:
        previous = os.read(fd, 8)
        counter = max(time.time_ns(), (struct.unpack("!Q", previous)[0] + 1) if len(previous) == 8 else 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, struct.pack("!Q", counter))
        return f"{counter:016x}" + uuid.uuid4().hex[:16]
    finally:
        os.close(fd)


def event(stream, action, **fields):
    """Write a protected event without making logging failures affect the caller."""
    if stream not in STREAMS:
        return
    record = None
    try:
        record = {"timestamp": _stamp(), "event_id": uuid.uuid4().hex, "request_id": current_id() or uuid.uuid4().hex,
                  "stream": stream, "action": action if isinstance(action, str) and _identifier.fullmatch(action) else "invalid_action", "fields": sanitize(fields)}
        with _locked() as directory:
            record["event_id"] = _sequence(directory)
            seconds, nanos = divmod(int(record["event_id"][:16], 16), 1_000_000_000)
            record["timestamp"] = (datetime.fromtimestamp(seconds, timezone.utc) + timedelta(microseconds=nanos // 1000)).isoformat(timespec="microseconds").replace("+00:00", "Z")
            data = (json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n").encode()
            if len(data) > min(MAX_RECORD_BYTES, SEGMENT_BYTES):
                record["fields"] = {key: value for key, value in record["fields"].items() if key in {"method", "route", "path_id", "status_code", "duration_ms", "outcome", "command"}}
                record["fields"]["truncated"] = True
                data = (json.dumps(record, separators=(",", ":")) + "\n").encode()
            _prune(directory, stream, len(data))
            name = stream + ".log"
            fd = _open(directory, name, os.O_CREAT | os.O_WRONLY | os.O_APPEND)
            if os.fstat(fd).st_size + len(data) > SEGMENT_BYTES:
                os.close(fd)
                os.rename(name, stream + "." + record["event_id"] + ".log", src_dir_fd=directory, dst_dir_fd=directory)
                fd = _open(directory, name, os.O_CREAT | os.O_WRONLY | os.O_APPEND)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
    except Exception:
        pass
    if record is not None:
        try:
            # Keep stdout available for machine-readable command results.
            # The original stream bypasses the management command diagnostic hook.
            sys.__stderr__.write(json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n")
            sys.__stderr__.flush()
        except Exception:
            pass


@contextmanager
def operation(action, request_id=None, **fields):
    """Correlate a root operation or retain the enclosing operation's identifier."""
    token = None
    trusted = isinstance(request_id, str) and re.fullmatch(r"[a-f0-9]{32}", request_id)
    if trusted or not current_id():
        token = _current.set(request_id if trusted else uuid.uuid4().hex)
    started = time.monotonic()
    event("access", action + ".start", **fields)
    try:
        yield current_id()
    except BaseException as exc:
        if isinstance(exc, SystemExit) and exc.code in (0, None):
            event("access", action + ".finished", **{**fields, "outcome": "success", "duration_ms": round((time.monotonic() - started) * 1000, 3)})
            raise
        event("error", action + ".failed", **{**fields, "exception": exc})
        event("access", action + ".finished", **{**fields, "outcome": "failed", "duration_ms": round((time.monotonic() - started) * 1000, 3)})
        raise
    else:
        event("access", action + ".finished", **{**fields, "outcome": "success", "duration_ms": round((time.monotonic() - started) * 1000, 3)})
    finally:
        if token is not None:
            _current.reset(token)


def _cursor(entry):
    return entry["event_id"]


@contextmanager
def _snapshot_files(stream, before=None, after=None):
    if stream not in STREAMS:
        raise ValueError("Invalid log selection")
    files = []
    try:
        with _locked() as directory:
            _prune(directory, stream)
            names = _names(directory, stream)
            for index, name in enumerate(names):
                upper = name[len(stream) + 1:-4] if name != stream + ".log" else None
                lower = names[index - 1][len(stream) + 1:-4] if index else None
                if after is not None and upper is not None and upper <= after:
                    continue
                if before is not None and lower is not None and lower >= before:
                    continue
                try:
                    fd = _open(directory, name, os.O_RDONLY)
                except FileNotFoundError:
                    continue
                files.append((fd, min(os.fstat(fd).st_size, SEGMENT_BYTES)))
        yield files
    finally:
        for fd, _ in files:
            os.close(fd)


def read_entries(stream, *, before=None, after=None, limit=100):
    """Read events newest first; after cursors catch up oldest pages first."""
    if stream not in STREAMS or (before is not None and after is not None):
        raise ValueError("Invalid log selection")
    for cursor in (before, after):
        if cursor is not None and not re.fullmatch(r"[a-f0-9]{32}", cursor):
            raise ValueError("Invalid log cursor")
    limit = min(1000, max(1, int(limit)))
    entries = []
    try:
        with _snapshot_files(stream, before, after) as files:
            selected = files if after is not None else reversed(files)
            for fd, size in selected:
                lines = _contents(fd, size).splitlines()
                if after is None:
                    lines.reverse()
                for line in lines:
                    try:
                        entry = json.loads(line)
                        cursor = _cursor(entry)
                        if (before is None or cursor < before) and (after is None or cursor > after):
                            entries.append(entry)
                    except (ValueError, KeyError, TypeError):
                        continue
                    if len(entries) > limit:
                        break
                if len(entries) > limit:
                    break
    except OSError:
        pass
    has_more = len(entries) > limit
    page = entries[:limit]
    if after is not None:
        page.reverse()
    return {"entries": page, "has_more": has_more,
            "next_before": _cursor(page[-1]) if page else before,
            "next_after": _cursor(page[0]) if page else after}


def copy_snapshot(stream, target):
    """Copy retained JSONL outside the writer lock using at most 64 KiB buffers.

    Storage and target errors propagate so a download cannot silently be truncated.
    """
    with _snapshot_files(stream) as files:
        for fd, size in files:
            remaining = size
            while remaining and (chunk := os.read(fd, min(65536, remaining))):
                target.write(chunk)
                remaining -= len(chunk)


def snapshot(stream):
    target = io.BytesIO()
    copy_snapshot(stream, target)
    return target.getvalue()


class AuditHandler(logging.Handler):
    def emit(self, record):
        try:
            if record.levelno >= logging.WARNING:
                fields = {"logger": digest(record.name), "level": record.levelname, "message_id": digest(record.getMessage())}
                if record.exc_info and record.exc_info[1]:
                    fields["exception"] = record.exc_info[1]
                event("error", "python.logging", **fields)
        except Exception:
            pass


class SafeConsoleFormatter(logging.Formatter):
    def format(self, record):
        try:
            return json.dumps({"timestamp": _stamp(), "request_id": current_id() or uuid.uuid4().hex, "logger": digest(record.name),
                               "level": record.levelname, "message_id": digest(record.getMessage()),
                               "exception": _exception(record.exc_info[1]) if record.exc_info and record.exc_info[1] else []}, separators=(",", ":"))
        except Exception:
            return json.dumps({"timestamp": _stamp(), "request_id": current_id() or uuid.uuid4().hex,
                               "action": "logging.format_failed"})


_PARAMETER_ENUMS = {
    "format": {"json", "csv", "xml"}, "order": {"asc", "desc"},
    "direction": {"incoming", "outgoing"}, "period": {"day", "month", "1h", "6h", "24h", "7d", "30d"},
    "status": {"pending", "accepted", "failed", "sent", "received"},
    "method": {"initialize", "ping", "tools/list", "tools/call", "notifications/initialized", "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"},
    "name": {"list_sms", "get_sms", "create_sms", "update_sms", "delete_sms", "send_sms", "get_sms_send_status"},
    "jsonrpc": {"2.0"}, "protocolVersion": {"2025-11-25", "2025-06-18", "2025-03-26"},
    "auth_method": {"password", "private_key"}, "key_source": {"paste", "generate"},
    "security": {"none", "tls", "starttls"}, "transport": {"ussd", "sms", "ussd_sms"},
    "enabled": {"on", "off", "true", "false", "0", "1"},
    "rest_key_action": {"keep", "replace", "revoke"}, "mcp_key_action": {"keep", "replace", "revoke"},
    "action": {"enable", "disable", "settings", "phone", "recognize", "review", "prepare", "start", "cancel", "choose-address", "generate-key", "change-address", "edit-access", "save-access", "check", "confirm-host", "trust", "test-email", "replace", "revoke", "save", "send", "test", "confirm", "finish", "retry"},
    "group": {"day", "month"}, "stream": set(STREAMS),
    "content_type": {"application/json", "application/x-www-form-urlencoded", "multipart/form-data", "text/plain"},
}

CLI_FLAGS = {"--once", "--noinput", "--no-input", "--check", "--dry-run", "--fake", "--fake-initial", "--verbosity", "--settings", "--database", "--traceback", "--skip-checks", "--deploy", "--clear", "--no-post-process", "--noreload", "--nostatic", "--insecure", "--parallel", "--keepdb", "--failfast", "--pattern", "--tag", "--exclude-tag", "--username", "--email", "--password", "--version", "--help", "-v", "-h"}
_PARAMETER_NAMES = set("params arguments capabilities clientInfo version tools resources prompts listChanged logging completions id pk ids page_size opened q unread read sender text received_at to from job_id idempotency_key username password password1 password2 password_action device recipient profile label subscriber_number destination marker currency from_email security auth_method rest_key rest_enabled rest_key_action rest_send_enabled mcp_key mcp_enabled mcp_key_action mcp_send_enabled csrfmiddlewaretoken phone email host port network address key_source public_key private_key fingerprint secret secret_action enabled threshold interval_hours recipients url subject body notification_email notification_sms query before after limit accept accept_encoding accept_language content_type content_length authorization cookie host origin referer user_agent x_forwarded_for x_forwarded_proto x_request_id mcp_protocol_version mcp_session_id idempotency_key cli_arguments flag value positional route_kwargs".split()) | set(_PARAMETER_ENUMS) | _numbers
# Only validated parameter shapes may stay numeric. In particular, "code" in an
# HTTP payload can be a private value even though protocol error codes are public.
_http_numbers = set("id ids pk page page_size opened limit offset port timeout interval_hours threshold content_length".split())
_numbers.update(_http_numbers)


def _parameter_plain(key, value):
    if key == "flag" and isinstance(value, str) and value in CLI_FLAGS:
        return True
    if key in _PARAMETER_ENUMS and isinstance(value, str) and value in _PARAMETER_ENUMS[key]:
        return True
    if key in ("received_at", "from", "to") and isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2}))?", value):
        return True
    return False


def _parameters(value, depth=0):
    if depth > 5:
        return digest(value)
    if isinstance(value, dict):
        output = {}
        for key, item in list(value.items())[:64]:
            key = str(key)
            display = key if key in _PARAMETER_NAMES else digest(key)
            if _private.search(key):
                output[display] = "<omitted>"
            elif isinstance(item, (list, tuple)):
                output[display] = [_parameter_value(key, part, depth) for part in item[:MAX_LIST_ITEMS]]
            else:
                output[display] = _parameter_value(key, item, depth)
        return output
    if isinstance(value, list):
        return [_parameters(item, depth + 1) for item in value[:MAX_LIST_ITEMS]]
    return digest(value)


def _parameter_value(key, value, depth):
    if key in _http_numbers and isinstance(value, (str, int, float)) and re.fullmatch(r"-?\d{1,12}(?:\.\d{1,6})?", str(value)):
        return value
    if _parameter_plain(key, value) or value is None or isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return _parameters(value, depth + 1)
    return digest(value)


class _ObservedStream:
    def __init__(self, stream):
        self.stream = stream
        self.sample = bytearray()
        self.size = 0
        self.mac = hmac.new(_key(), digestmod=hashlib.sha256)

    def _observe(self, data):
        self.size += len(data)
        self.mac.update(data)
        if len(self.sample) < MAX_OBSERVED_BODY:
            self.sample.extend(data[:MAX_OBSERVED_BODY - len(self.sample)])
        return data

    def read(self, *args, **kwargs):
        return self._observe(self.stream.read(*args, **kwargs))

    def readline(self, *args, **kwargs):
        return self._observe(self.stream.readline(*args, **kwargs))

    def __getattr__(self, name):
        return getattr(self.stream, name)


class AuditMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _current.set(uuid.uuid4().hex)
        request.audit_request_id = current_id()
        started = time.monotonic()
        observed = None
        try:
            try:
                observed = _ObservedStream(request._stream)
                request._stream = observed
            except Exception:
                pass
            response = self.get_response(request)
            response["X-Request-ID"] = current_id()
            if getattr(response, "streaming", False):
                self._wrap_stream(response, current_id())
            self._record(request, response.status_code, observed, started)
            if response.status_code >= 400:
                event("error", "http.status", status_code=response.status_code, method=request.method,
                      route=self._route(request))
            return response
        except BaseException as exc:
            event("error", "http.exception", exception=exc, method=request.method, route=self._route(request))
            self._record(request, 500, observed, started)
            raise
        finally:
            _current.reset(token)

    @staticmethod
    def _wrap_stream(response, request_id):
        content = response.streaming_content
        if response.is_async:
            async def wrapped():
                token = _current.set(request_id)
                try:
                    async for chunk in content:
                        yield chunk
                except BaseException as exc:
                    event("error", "http.streaming_failed", exception=exc)
                    raise
                finally:
                    _current.reset(token)
        else:
            def wrapped():
                token = _current.set(request_id)
                try:
                    yield from content
                except BaseException as exc:
                    event("error", "http.streaming_failed", exception=exc)
                    raise
                finally:
                    _current.reset(token)
        response.streaming_content = wrapped()

    @staticmethod
    def _route(request):
        match = getattr(request, "resolver_match", None)
        if match is not None:
            return str(match.route)
        return "unresolved"

    def _record(self, request, status, observed, started):
        try:
            parameters = {"query": _parameters(dict(request.GET.lists()))}
            headers = {key.lower().replace("-", "_"): value for key, value in request.headers.items()}
            parameters["headers"] = _parameters(headers)
            if getattr(request, "resolver_match", None):
                parameters["route_kwargs"] = _parameters(request.resolver_match.kwargs)
            if hasattr(request, "_post"):
                parameters["form"] = _parameters(dict(request._post.lists()))
            body = getattr(request, "_body", None)
            if body is None and observed is not None and observed.size <= MAX_OBSERVED_BODY and request._read_started:
                body = bytes(observed.sample)
            if body is not None:
                if request.content_type == "application/json" and len(body) <= MAX_OBSERVED_BODY:
                    try:
                        parameters["json"] = _parameters(json.loads(body))
                    except (ValueError, UnicodeError):
                        parameters["body_id"] = digest(body)
                elif not hasattr(request, "_post"):
                    parameters["body_id"] = digest(body)
            elif observed is not None and observed.size:
                parameters["body_id"] = "hmac-sha256:" + observed.mac.hexdigest()
            if hasattr(request, "_files"):
                parameters["files"] = [{"filename_id": digest(file.name), "size": file.size}
                                       for _, files in list(request._files.lists())[:32] for file in files[:8]]
            event("access", "http.request", method=request.method, route=self._route(request),
                  path_id=digest(request.path), client_id=digest(request.META.get("REMOTE_ADDR", "")),
                  status_code=status, parameters=parameters,
                  body_bytes=observed.size if observed else 0,
                  duration_ms=round((time.monotonic() - started) * 1000, 3))
        except Exception:
            event("access", "http.request", method=request.method, status_code=status, body_state="unavailable")


def install_exception_hook():
    """Keep uncaught process and thread failures private in console output."""
    def hook(kind, exc, tb):
        event("error", "process.uncaught", exception=exc)
    def thread_hook(args):
        hook(args.exc_type, args.exc_value, args.exc_traceback)
    sys.excepthook = hook
    threading.excepthook = thread_hook
    sys.unraisablehook = lambda args: hook(args.exc_type, args.exc_value, args.exc_traceback)
    logging.captureWarnings(True)
