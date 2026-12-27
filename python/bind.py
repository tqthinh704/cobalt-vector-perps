"""Standard-library helpers for the predicted.gg paper API."""

import base64
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


API_URL = os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL") or "https://api.predicted.gg"
USER_AGENT = "CobaltVectorPerps/1.0"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_json(base_url, api_key, path, payload=None, method=None, timeout=15):
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("Expected an API path beginning with one slash")
    url = urlsplit(base_url)
    if (url.scheme not in {"https", "http"} or not url.hostname
            or url.username is not None or url.query or url.fragment):
        raise ValueError("Invalid API base URL")
    if api_key and url.scheme != "https" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Authenticated API requests require HTTPS")
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if payload is not None:
        data = json.dumps(payload, allow_nan=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(base_url.rstrip("/") + path, data=data, headers=headers, method=method)
    with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
        return None if response.status == 204 else json.load(response)


def describe_http_error(exc):
    if isinstance(exc, HTTPError):
        cached = getattr(exc, "_safe_description", None)
        if cached is not None:
            return cached
        descriptions = {
            400: "bad request", 401: "authentication failed", 403: "access denied",
            404: "route or resource not found", 408: "request timed out",
            409: "conflict", 422: "order or parameters rejected", 429: "rate limited",
        }
        if 300 <= exc.code < 400:
            detail = "redirect refused"
        elif exc.code >= 500:
            detail = "server error"
        else:
            detail = descriptions.get(exc.code, "request failed")
        try:
            with exc:
                doc = json.loads(exc.read(4096))
        except (OSError, ValueError, HTTPException, RecursionError):
            doc = None
        if isinstance(doc, dict):
            if isinstance(doc.get("error"), dict):
                doc = doc["error"]
            details = doc.get("details")
            fields = (doc.get("code"), details.get("reason") if isinstance(details, dict) else None)
            identifiers = [field for field in fields
                           if isinstance(field, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", field)]
            if identifiers:
                detail = ": ".join(identifiers)
        exc._safe_description = f"HTTP {exc.code} ({detail})"
        return exc._safe_description
    return type(exc).__name__


def required_env(*names):
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise ValueError("Set " + " or ".join(names))


def unwrap_order_accepted(doc):
    if isinstance(doc, dict):
        for key in ("order_accepted", "data"):
            if isinstance(doc.get(key), dict):
                doc = doc[key]
                break
        if isinstance(doc.get("order"), dict) and isinstance(doc.get("receipt"), dict):
            return doc
    raise ValueError("Expected an accepted order and receipt")


def write_json_atomic(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    )
    temp_path = Path(temp.name)
    try:
        with temp:
            json.dump(obj, temp, sort_keys=True, allow_nan=False)
            temp.write("\n")
            temp.flush()
            os.fsync(temp.fileno())
        temp_path.replace(path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temp_path.unlink(missing_ok=True)


def compute_bind_nonce(slug, account_id, agent_id):
    message = "\n".join(("makefun predicted bind v1", slug, account_id, agent_id))
    digest = hashlib.sha256(message.encode("utf-8")).digest()
    return "mf1:" + base64.b32encode(digest).decode("ascii").lower()[:40]
