"""Pagination automatique : toutes les pages d'une liste, agrégées en une seule réponse JSON.

Quatre méthodes : ``link_header`` (GitHub, GitLab : en-tête ``Link: <…>; rel="next"``),
``page_param`` (``?page=2``), ``offset_limit`` (``?offset=100&limit=100``) et ``cursor`` (un
curseur lu dans la page précédente). Le résultat est toujours un tableau JSON.

Si une page échoue (après la première), si ``max_pages`` est atteint ou si le délai total est
dépassé, la pagination est *interrompue* : ``paginate`` rend ce qu'elle a et dit pourquoi, et
l'appelant applique ``on_partial`` (erreur 502, ou données partielles signalées par un en-tête).
"""

from __future__ import annotations

import dataclasses
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

import httpx

from .dotted import dig
from .errors import GatewayError

if TYPE_CHECKING:  # proxy importe routes, qui importe ce module : pas d'import à l'exécution
    from .proxy import UpstreamRequest, UpstreamResponse

MAX_CURSOR_CHARS = 2000


@dataclass(frozen=True)
class Pagination:
    method: str
    max_pages: int = 100
    page_size: int | None = None
    size_param: str = "per_page"
    items_path: str | None = None  # où est la liste, si la page est un objet
    on_partial: str = "error"  # "error" (502) ou "header" (X-Gateway-Partial: true)
    timeout: float = 120.0  # durée totale, toutes pages comprises
    page_param: str = "page"
    start: int = 1
    offset_param: str = "offset"
    limit_param: str = "limit"
    cursor_param: str = "cursor"
    next_cursor_path: str | None = None

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> Pagination:
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{key: value for key, value in doc.items() if key in names})


@dataclass
class Paged:
    first: UpstreamResponse  # la première réponse
    items: list[Any] | None = None  # None : la première réponse n'est pas un succès, à relayer
    pages: int = 0
    problem: str | None = None  # pourquoi la pagination s'est arrêtée avant la fin


@dataclass
class _Walk:
    """Où en est le parcours : de quoi construire la page suivante."""

    spec: Pagination
    origin: tuple[str, str, int | None]
    seen: set[str] = field(default_factory=set)
    page: int = 0
    offset: int = 0


class _Stop(Exception):
    """Fin anormale du parcours : le message explique pourquoi (il va dans les logs)."""


_LINK = re.compile(r"<([^>]*)>([^,<]*)")
_REL = re.compile(r'rel\s*=\s*"?([^";]*)"?', re.IGNORECASE)


def next_link(headers: httpx.Headers) -> str | None:
    """L'URL de ``rel="next"`` dans les en-têtes ``Link``."""
    for value in headers.get_list("link"):
        for link in _LINK.finditer(value):
            rel = _REL.search(link.group(2))
            if rel and "next" in rel.group(1).lower().split():
                return link.group(1).strip()
    return None


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = httpx.URL(url)
    default = {"http": 80, "https": 443}.get(parsed.scheme)
    return parsed.scheme, parsed.host, parsed.port or default


def _with_param(request: UpstreamRequest, name: str, value: object) -> UpstreamRequest:
    return replace(request, url=str(httpx.URL(request.url).copy_set_param(name, str(value))))


def _first_request(spec: Pagination, request: UpstreamRequest, walk: _Walk) -> UpstreamRequest:
    if spec.method == "page_param":
        walk.page = spec.start
        request = _with_param(request, spec.page_param, walk.page)
    elif spec.method == "offset_limit":
        request = _with_param(request, spec.offset_param, 0)
        request = _with_param(request, spec.limit_param, spec.page_size or 100)
    if spec.page_size and spec.method != "offset_limit":
        request = _with_param(request, spec.size_param, spec.page_size)
    walk.seen.add(request.url)
    return request


def _items(spec: Pagination, payload: Any) -> list[Any]:
    found = dig(payload, spec.items_path) if spec.items_path else payload
    if not isinstance(found, list):
        where = f" à '{spec.items_path}'" if spec.items_path else ""
        raise _Stop(f"liste JSON attendue{where}")
    return found


def _next(
    walk: _Walk, current: UpstreamRequest, response: UpstreamResponse, payload: Any, count: int
) -> UpstreamRequest | None:
    """La requête de la page suivante, ou None si c'était la dernière."""
    spec = walk.spec
    if spec.method == "link_header":
        link = next_link(response.headers)
        if link is None:
            return None
        url = urljoin(current.url, link)
        if _origin(url) != walk.origin:
            raise _Stop("le lien 'next' mène vers un autre serveur")
        nxt = replace(current, url=url)
    elif spec.method == "cursor":
        cursor = dig(payload, spec.next_cursor_path or "")
        if cursor in (None, "", 0):
            return None
        if isinstance(cursor, bool) or not isinstance(cursor, str | int):
            raise _Stop("curseur suivant de type inattendu")
        if len(str(cursor)) > MAX_CURSOR_CHARS:
            raise _Stop("curseur suivant trop long")
        nxt = _with_param(current, spec.cursor_param, cursor)
    else:
        size = spec.page_size or (100 if spec.method == "offset_limit" else None)
        if count == 0 or (size is not None and count < size):
            return None
        if spec.method == "page_param":
            walk.page += 1
            nxt = _with_param(current, spec.page_param, walk.page)
        else:
            walk.offset += count
            nxt = _with_param(current, spec.offset_param, walk.offset)
    if nxt.url in walk.seen:
        raise _Stop("la pagination tourne en boucle (même page demandée deux fois)")
    walk.seen.add(nxt.url)
    return nxt


async def paginate(
    spec: Pagination,
    request: UpstreamRequest,
    fetch: Callable[[UpstreamRequest], Awaitable[UpstreamResponse]],
    *,
    max_bytes: int,
    clock: Callable[[], float] = time.monotonic,
) -> Paged:
    """Parcourt les pages avec `fetch` (qui gère jeton et nouvelles tentatives)."""
    started = clock()
    walk = _Walk(spec, _origin(request.url))
    current = _first_request(spec, request, walk)
    items: list[Any] = []
    first: UpstreamResponse | None = None
    size = 0
    pages = 0
    while True:
        try:
            response = await fetch(current)
        except GatewayError as exc:
            if pages == 0:
                raise
            assert first is not None  # une page au moins a réussi
            return Paged(first, items, pages, f"page {pages + 1} : {exc.code}")
        first = first or response
        if not 200 <= response.status < 300:
            if pages == 0:
                return Paged(response)  # 404, 5xx… : relayé tel quel, comme sans pagination
            return Paged(first, items, pages, f"page {pages + 1} : HTTP {response.status}")
        size += len(response.body)
        try:
            if size > max_bytes:
                raise _Stop("taille maximale des réponses dépassée")
            try:
                payload = json.loads(response.body)
            except ValueError:
                raise _Stop("réponse qui n'est pas du JSON") from None
            page = _items(spec, payload)
        except _Stop as stop:
            if pages == 0:
                raise GatewayError(
                    502, "pagination_failed", "Pagination impossible : réponse amont inattendue."
                ) from None
            return Paged(first, items, pages, f"page {pages + 1} : {stop}")
        items.extend(page)
        pages += 1
        try:
            upcoming = _next(walk, current, response, payload, len(page))
        except _Stop as stop:  # cette page-ci est bonne, c'est la suivante qu'on ne peut pas lire
            return Paged(first, items, pages, f"après la page {pages} : {stop}")
        if upcoming is None:
            return Paged(first, items, pages)
        if pages >= spec.max_pages:
            return Paged(first, items, pages, f"max_pages ({spec.max_pages}) atteint")
        if clock() - started > spec.timeout:
            return Paged(first, items, pages, f"délai total de {spec.timeout:g} s dépassé")
        current = upcoming
