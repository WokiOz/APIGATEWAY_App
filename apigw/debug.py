"""Mode ``"debug": true`` d'une route : ce qui est envoyé et reçu, et le ``curl`` équivalent.

Tout est masqué deux fois : par le nom (un en-tête ``Authorization``, un champ ``password``…
est toujours remplacé par ``***``) et par la valeur (tout secret connu, voir ``logs.masker``).
Ces informations ne vont que dans les logs, jamais dans la réponse au client.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .proxy import UpstreamRequest, UpstreamResponse
from .secrets import looks_sensitive

MASK = "***"
PREVIEW_CHARS = 500


def mask_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        name: MASK if looks_sensitive(name) or name.lower() == "set-cookie" else value
        for name, value in headers.items()
    }


def mask_url(url: str) -> str:
    parts = urlsplit(url)
    query = [
        (name, MASK if looks_sensitive(name) and value else value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(parts._replace(query=urlencode(query, safe="*")))


def _mask_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: MASK
            if isinstance(v, str) and v and looks_sensitive(k, strict=False)
            else _mask_json(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_mask_json(v) for v in value]
    return value


def mask_body(content: bytes | None) -> str | None:
    if not content:
        return None
    try:
        return json.dumps(_mask_json(json.loads(content)), ensure_ascii=False)
    except ValueError:
        return f"<{len(content)} octets>"


def curl_command(request: UpstreamRequest) -> str:
    """La commande curl qui rejouerait l'appel amont, valeurs secrètes masquées."""
    words = ["curl", "-X", request.method, shlex.quote(mask_url(request.url))]
    for name, value in mask_headers(request.headers).items():
        words += ["-H", shlex.quote(f"{name}: {value}")]
    body = mask_body(request.content)
    if body is not None:
        words += ["--data-raw", shlex.quote(body)]
    return " ".join(words)


def describe_request(request: UpstreamRequest) -> dict[str, Any]:
    return {
        "method": request.method,
        "url": mask_url(request.url),
        "headers": mask_headers(request.headers),
        "body": mask_body(request.content),
        "curl": curl_command(request),
    }


def describe_response(response: UpstreamResponse) -> dict[str, Any]:
    info: dict[str, Any] = {
        "status": response.status,
        "headers": mask_headers(dict(response.headers)),
        "size": len(response.body),
    }
    if response.status >= 400:  # un message d'erreur aide ; une réponse normale peut être sensible
        info["preview"] = response.body[:PREVIEW_CHARS].decode("utf-8", errors="replace")
    return info
