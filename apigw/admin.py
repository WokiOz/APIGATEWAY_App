"""Administration : ``/_admin/*``, protégé par une clé distincte (le secret ``ADMIN_KEY``).

* ``GET  /_admin/routes``         page HTML : les routes (méthodes, chemin, lien) et les fichiers de
                                  configuration refusés ;
* ``GET  /_admin/routes/details`` JSON : chaque route, ses secrets (présents ou non, jamais leur
                                  valeur), son fournisseur d'authentification (jeton présent,
                                  expiration, dernière erreur), ses fichiers déposés (taille, date,
                                  dernier état de chargement), les consommateurs, les erreurs ;
* ``POST /_admin/cache/purge``    vide le cache, en entier ou pour une route (``?route=<id>``).

Rien ici ne montre une valeur secrète : la configuration est affichée telle qu'elle est écrite (donc
avec ses ``${secret:NOM}``), et tout ce qui sort passe une dernière fois par le masque des logs.
"""

from __future__ import annotations

import html
import logging
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .auth_inbound import KeyCheck
from .config import Snapshot
from .errors import GatewayError, method_not_allowed
from .files import FileStatus
from .loaders import ClientConfig
from .logs import masker
from .routes import PARAM_RE, Route

if TYPE_CHECKING:
    from .gateway import Gateway

log = logging.getLogger("apigw.admin")

ADMIN_CONSUMER = "_admin"  # le « consommateur » des logs ; aucun client ne peut porter ce nom
# Rien de ce que la gateway affiche ne doit être mis en cache, ni interprété autrement que prévu.
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
# Page sans script ni ressource externe : le navigateur n'en exécute ni n'en charge aucun.
PAGE_HEADERS = HEADERS | {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
}


def iso(timestamp: float) -> str:
    stamp = datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")
    return stamp.replace("+00:00", "Z")


class Admin:
    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway

    async def handle(self, request: Request, fields: dict[str, Any]) -> Response:
        """Authentifie (401 sans la clé d'administration), puis aiguille."""
        self.gateway.inbound.authenticate_admin(request)
        fields["consumer"] = ADMIN_CONSUMER
        handlers = {
            "/_admin": {"GET": self._index},
            "/_admin/routes": {"GET": self._page},
            "/_admin/routes/details": {"GET": self._details},
            "/_admin/cache/purge": {"POST": self._purge},
        }
        path = request.scope["path"]
        known = handlers.get("/_admin" if path == "/_admin/" else path)
        if known is None:
            raise GatewayError(404, "not_found", "Route inconnue.")
        method = "GET" if request.method == "HEAD" else request.method
        if method not in known:
            raise method_not_allowed(set(known))
        return await known[method](request)

    # ------------------------------------------------------------------------------ les pages

    async def _index(self, _request: Request) -> Response:
        return RedirectResponse("/_admin/routes", status_code=307, headers=HEADERS)

    async def _page(self, _request: Request) -> Response:
        gateway = self.gateway
        snapshot = gateway.config.snapshot
        status = gateway.health_report()[1]["status"]
        return HTMLResponse(render_page(snapshot, status), headers=PAGE_HEADERS)

    async def _details(self, _request: Request) -> Response:
        return JSONResponse(self.details(), headers=HEADERS)

    async def _purge(self, request: Request) -> Response:
        route_id = request.query_params.get("route")
        if route_id is not None and route_id not in {
            route.id for route in self.gateway.config.snapshot.routes
        }:
            raise GatewayError(
                404, "unknown_route", "Route inconnue (voir /_admin/routes/details)."
            )
        purged = await self.gateway.purge_cache(route_id)
        log.info("cache purgé", extra={"purged": purged, "purged_route": route_id or "*"})
        return JSONResponse({"purged": purged, "route": route_id}, headers=HEADERS)

    # ------------------------------------------------------------------------------- le détail

    def details(self) -> Any:
        gateway = self.gateway
        snapshot = gateway.config.snapshot
        providers = {status["name"]: status for status in gateway.auth.status()}
        files = gateway.files.status()
        _, checks = gateway.inbound.checks(snapshot.clients)
        by_name = {check.name: check for check in checks}
        payload = {
            "generated_at": iso(time.time()),
            "config_loaded_at": iso(snapshot.loaded_at) if snapshot.loaded_at else None,
            "routes": [
                self._route(route, snapshot, providers, files)
                for route in sorted(snapshot.routes, key=lambda r: r.id)
            ],
            "auth": [
                providers[name] | {"secrets": self._secrets(snapshot.auth[name].secrets)}
                for name in sorted(providers)
                if name in snapshot.auth
            ],
            "clients": [
                self._client(client, by_name[client.name]) for client in snapshot.clients.values()
            ],
            "files": [_file(status) for status in files],
            "errors": [
                {"file": e.file, "message": e.message, "previous_kept": e.kept_previous}
                for e in snapshot.errors
            ],
        }
        return masker.mask_obj(payload)  # dernière barrière : une valeur secrète connue devient ***

    def _secrets(self, names: Any) -> dict[str, str]:
        return {
            name: "present" if self.gateway.secrets.has(name) else "missing"
            for name in sorted(names)
        }

    def _route(
        self,
        route: Route,
        snapshot: Snapshot,
        providers: dict[str, dict[str, Any]],
        files: list[FileStatus],
    ) -> dict[str, Any]:
        names = set(route.secrets)
        provider = snapshot.auth.get(route.auth) if route.auth else None
        if provider:
            names |= provider.secrets
        secrets = self._secrets(names)
        info: dict[str, Any] = {
            "id": route.id,
            "file": route.file,
            "path": route.path,
            "methods": list(route.methods),
            "public": route.public,
            "type": "local_file" if route.local_file is not None else "upstream",
            "description": route.description,
            "degraded": "missing" in secrets.values(),
            "secrets": secrets,
            "definition": route.definition,  # tel qu'écrit : des ${secret:NOM}, jamais de valeur
        }
        if route.auth:
            info["auth"] = providers.get(route.auth)
        if route.local_file is not None:
            info["files"] = _route_files(route.local_file, files)
        return info

    @staticmethod
    def _client(client: ClientConfig, check: KeyCheck) -> dict[str, Any]:
        key: dict[str, Any] = {"secret": client.key_secret, "state": check.state}
        if check.detail:
            key["same_as"] = check.detail
        return {
            "name": client.name,
            "file": client.file,
            "description": client.description,
            "routes": list(client.routes),
            "key": key,
        }


# ------------------------------------------------------------------------------ fichiers déposés


def _route_files(template: str, files: list[FileStatus]) -> list[dict[str, Any]]:
    """Les fichiers lus que décrit le `local_file` d'une route (un par valeur de paramètre)."""
    parts = []
    last = 0
    for found in PARAM_RE.finditer(template):
        parts.append(re.escape(template[last : found.start()]))
        parts.append("[^/]+")
        last = found.end()
    parts.append(re.escape(template[last:]))
    pattern = re.compile("".join(parts))
    matching = [status for status in files if pattern.fullmatch(status.file)]
    if not matching and not PARAM_RE.search(template):
        return [{"file": template, "state": "not_loaded"}]  # pas encore demandé : pas encore lu
    return [_file(status) for status in matching]


def _file(status: FileStatus) -> dict[str, Any]:
    if status.error is None:
        state = "ok"
    else:  # la version présente sur le disque est refusée
        state = "stale" if status.version else "refused"  # stale : la précédente reste servie
    info: dict[str, Any] = {"file": status.file, "state": state}
    if status.version:
        info |= {
            "size": status.size,
            "modified": iso(status.mtime),
            "version": status.version,
        }
    if status.error is not None:
        info["error"] = status.error
    return info


# ----------------------------------------------------------------------------------- la page HTML

CSS = """
:root{color-scheme:light dark;--bg:#f5f6f8;--card:#fff;--fg:#1d2433;--muted:#667085;--line:#e5e7eb;
--accent:#2f5bea;--ok:#067647;--okbg:#e7f6ee;--warn:#9a5b00;--warnbg:#fdf3dc;--bad:#b42318;
--badbg:#fdeceb}
@media(prefers-color-scheme:dark){:root{--bg:#0e1320;--card:#161c2c;--fg:#e8ebf2;--muted:#9aa4b8;
--line:#263049;--accent:#8aa8ff;--ok:#5fd7a1;--okbg:#10301f;--warn:#f2c05c;--warnbg:#342707;
--bad:#ff9d94;--badbg:#3a1714}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1080px;margin:0 auto;padding:32px 20px 56px}
header{display:flex;flex-wrap:wrap;align-items:center;gap:12px}
h1{font-size:22px;margin:0;letter-spacing:-.01em}
h2{font-size:15px;margin:0 0 4px}
.sub{color:var(--muted);margin:4px 0 22px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;
margin-bottom:20px}
table{width:100%;border-collapse:collapse}
th{text-align:left;font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);
padding:12px 16px;border-bottom:1px solid var(--line)}
td{padding:12px 16px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}
code{font:13px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
code em{font-style:normal;color:var(--accent)}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.m{display:inline-block;font:600 12px ui-monospace,Menlo,Consolas,monospace;border-radius:6px;
padding:1px 7px;margin:0 4px 2px 0;background:var(--line)}
.get{color:var(--ok)}.post{color:var(--accent)}.put,.patch{color:var(--warn)}.delete{color:var(--bad)}
.tag{display:inline-block;border-radius:999px;padding:1px 10px;font-size:12px;font-weight:600}
.open,.ok{background:var(--okbg);color:var(--ok)}
.closed{background:var(--line);color:var(--muted)}
.degraded{background:var(--warnbg);color:var(--warn)}
.error{background:var(--badbg);color:var(--bad)}
.muted{color:var(--muted)}
small{color:var(--muted)}
.problems{padding:16px 20px;border-color:var(--bad)}
.problems li{margin:6px 0}
footer{color:var(--muted);font-size:13px}
@media(max-width:760px){th:nth-child(4),td:nth-child(4),th:nth-child(5),td:nth-child(5)
{display:none}}
"""


def _e(value: object) -> str:
    # Masqué avant d'être échappé : une valeur secrète connue ne s'affiche jamais, et le balisage de
    # la page, lui, n'est pas touché.
    return html.escape(masker.mask(str(value)), quote=True)


def _path_html(route: Route) -> str:
    """Le chemin, avec ses {paramètres} mis en valeur. Cliquable quand on peut l'ouvrir tel quel
    (GET, sans paramètre) : une route fermée répond 401 à un navigateur, qui n'envoie pas de clé."""
    pieces = re.split(r"(\{[A-Za-z_][A-Za-z0-9_]*\})", route.path)
    text = "".join(f"<em>{_e(p)}</em>" if p.startswith("{") else _e(p) for p in pieces)
    if "GET" in route.methods and not PARAM_RE.search(route.path):
        return f'<a href="{_e(quote(route.path, safe="/"))}"><code>{text}</code></a>'
    return f"<code>{text}</code>"


def _source_html(route: Route) -> str:
    if route.local_file is not None:
        return f"fichier déposé<br><small><code>{_e(route.local_file)}</code></small>"
    host = urlsplit(route.upstream or "").hostname or "?"
    via = f"<br><small>auth : {_e(route.auth)}</small>" if route.auth else ""
    return f"{_e(host)}{via}"


def _row(route: Route) -> str:
    methods = "".join(f'<span class="m {_e(m.lower())}">{_e(m)}</span>' for m in route.methods)
    access = (
        '<span class="tag open">publique</span>'
        if route.public
        else '<span class="tag closed">clé requise</span>'
    )
    return (
        f"<tr><td>{methods}</td><td>{_path_html(route)}</td><td>{access}</td>"
        f"<td>{_source_html(route)}</td>"
        f'<td class="muted">{_e(route.description)}</td></tr>'
    )


def render_page(snapshot: Snapshot, status: str) -> str:
    routes = sorted(snapshot.routes, key=lambda r: (r.path, r.id))
    clients = len(snapshot.clients)
    count = len(routes)
    body = [
        "<header><h1>API Gateway</h1>",
        f'<span class="tag {_e(status)}">{_e(status)}</span></header>',
        f'<p class="sub">{count} route{"s" if count > 1 else ""} · '
        f"{clients} consommateur{'s' if clients > 1 else ''}"
        + (
            f" · configuration chargée le {_e(iso(snapshot.loaded_at))}"
            if snapshot.loaded_at
            else ""
        )
        + "</p>",
    ]
    if snapshot.errors:
        items = "".join(
            f"<li><code>{_e(e.file)}</code> : {_e(e.message)}"
            + (
                " <small>(la dernière version valide reste en service)</small>"
                if e.kept_previous
                else ""
            )
            + "</li>"
            for e in snapshot.errors
        )
        body.append(
            '<section class="card problems"><h2>Configuration refusée</h2>'
            f"<ul>{items}</ul></section>"
        )
    if routes:
        rows = "".join(_row(route) for route in routes)
        body.append(
            '<section class="card"><table><thead><tr><th>Méthodes</th><th>Chemin</th>'
            "<th>Accès</th><th>Source</th><th>Description</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></section>"
        )
    else:
        body.append('<section class="card problems"><h2>Aucune route chargée</h2></section>')
    body.append(
        '<footer><a href="/_admin/routes/details">Détails (JSON)</a> · '
        '<a href="/health">/health</a></footer>'
    )
    return (
        '<!doctype html><html lang="fr"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex"><link rel="icon" href="data:,">'
        f"<title>API Gateway · routes</title><style>{CSS}</style></head>"
        f"<body><main>{''.join(body)}</main></body></html>"
    )
