"""Serveur MCP (HTTP streamable) exposant les ventes Shotgun d'un organisateur.

Outils :
  - list_events        : événements actifs / passés / tous
  - event_report       : rapport de ventes complet d'un événement (billets,
                         revenu net, remboursement potentiel, quotas, audience)
  - dashboard          : vue agrégée de tous les événements actifs

Toutes les données renvoyées sont agrégées — aucune donnée personnelle.
Auth : si MCP_AUTH_TOKEN est défini, l'en-tête « Authorization: Bearer <token> »
est exigé sur toutes les requêtes.
"""

from __future__ import annotations

import os
from typing import Any

import uvicorn
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from shotgun_client import ShotgunClient, is_ended_event

load_dotenv()

SHOTGUN_TOKEN = os.getenv("SHOTGUN_TOKEN", "")
ORGANIZER_ID = os.getenv("SHOTGUN_ORGANIZER_ID", "")
MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN", "").strip()
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8790"))
# Hôtes autorisés (protection anti-DNS-rebinding). nginx transmet l'hôte public ;
# on l'autorise via MCP_PUBLIC_HOST (ex. shotgun-mcp.45.90.122.158.sslip.io).
MCP_PUBLIC_HOST = os.getenv("MCP_PUBLIC_HOST", "").strip()

client = ShotgunClient(SHOTGUN_TOKEN, ORGANIZER_ID)

server = MCPServer(
    name="shotgun-sales",
    title="Shotgun — Ventes",
    version="1.0.0",
    instructions=(
        "Serveur non officiel pour suivre les ventes d'événements Shotgun d'un "
        "organisateur. Utilise list_events pour lister les soirées, event_report "
        "pour le détail des ventes d'une soirée (accepte un id, un slug ou un nom), "
        "et dashboard pour la vue globale. Montants en euros, données agrégées."
    ),
)


# --------------------------------------------------------------------------- #
# Mise en forme
# --------------------------------------------------------------------------- #
def _event_summary(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": event["id"],
        "name": event["name"],
        "start_time": event.get("start_time"),
        "end_time": event.get("end_time"),
        "venue": event.get("venue"),
        "left_tickets": event.get("left_tickets", 0),
        "url": event.get("url"),
        "cover_url": event.get("cover_url"),
        "status": "past" if is_ended_event(event) else "active",
    }


def _shape_report(event: dict[str, Any], stats: dict[str, Any]) -> dict[str, Any]:
    sold = stats["valid"] + stats["scanned"]
    left = max(int(event.get("left_tickets", 0)), 0)
    capacity = sold + left
    quotas = event.get("deal_quotas") or {}

    deals = []
    for name, ds in sorted(stats["by_deal"].items(), key=lambda kv: (-kv[1]["revenue"], -kv[1]["sold"])):
        quota = quotas.get(name)
        deals.append(
            {
                "name": name,
                "sold": ds["sold"],
                "quota": quota,
                "revenue": ds["revenue"],
                "sold_out": bool(quota and ds["sold"] >= quota),
            }
        )

    gender = stats.get("by_gender") or {}
    female, male = int(gender.get("female", 0)), int(gender.get("male", 0))
    known = female + male
    cities = stats.get("by_city") or {}
    city_total = sum(cities.values()) or 1
    top_cities = [
        {"city": c, "count": n, "percent": round(n * 100 / city_total)}
        for c, n in sorted(cities.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:5]
    ]

    return {
        "event": _event_summary(event),
        "sales": {
            "sold": sold,
            "valid": stats["valid"],
            "scanned": stats["scanned"],
            "canceled": stats["canceled"],
            "left_tickets": left,
            "capacity": capacity,
            "fill_rate_percent": round(sold * 100 / capacity) if capacity else None,
        },
        "revenue": {
            "gross_eur": stats["revenue"],
            "shotgun_fees_eur": stats["service_fees"],
            "net_eur": stats["net_revenue"],
            "refundable_tonight_eur": stats["refundable_revenue"],
        },
        "velocity": {
            "sold_last_1h": stats["sold_last_1h"],
            "sold_last_24h": stats["sold_last_24h"],
        },
        "deals": deals,
        "audience": {
            "female": female,
            "male": male,
            "unknown": int(gender.get("other", 0)),
            "percent_female": round(female * 100 / known) if known else None,
            "top_cities": top_cities,
        },
    }


# --------------------------------------------------------------------------- #
# Outils MCP
# --------------------------------------------------------------------------- #
@server.tool()
async def list_events(status: str = "active") -> dict[str, Any]:
    """Liste les événements de l'organisateur.

    Args:
        status: "active" (à venir / en cours), "past" (terminés) ou "all".
    """
    status = (status or "active").lower()
    if status == "past":
        events = await client.get_past_events(force_refresh=True)
    elif status == "all":
        events = await client.get_events(force_refresh=True)
    else:
        events = await client.get_active_events(force_refresh=True)
    return {"status": status, "count": len(events), "events": [_event_summary(e) for e in events]}


@server.tool()
async def event_report(event: str) -> dict[str, Any]:
    """Rapport de ventes complet d'un événement.

    Args:
        event: identifiant, slug ou nom (partiel) de l'événement.

    Renvoie billets vendus/scannés/restants, revenu brut & net après frais
    Shotgun, remboursement potentiel ce soir, ventes par tarif avec quotas,
    rythme de vente et audience (agrégés).
    """
    found = await client.find_event(event)
    if found is None:
        return {"error": f"Aucun événement trouvé pour « {event} »."}
    stats = await client.get_event_stats(str(found["id"]), force_refresh=True)
    return _shape_report(found, stats)


@server.tool()
async def dashboard() -> dict[str, Any]:
    """Vue agrégée de tous les événements actifs (ventes, CA, CA net, restants)."""
    events = await client.get_active_events(force_refresh=True)
    total = {"events": len(events), "sold": 0, "scanned": 0, "revenue_eur": 0.0, "net_eur": 0.0, "left_tickets": 0}
    rows = []
    for event in events:
        stats = await client.get_event_stats(str(event["id"]), force_refresh=True)
        sold = stats["valid"] + stats["scanned"]
        total["sold"] += sold
        total["scanned"] += stats["scanned"]
        total["revenue_eur"] += stats["revenue"]
        total["net_eur"] += stats["net_revenue"]
        total["left_tickets"] += max(int(event.get("left_tickets", 0)), 0)
        rows.append(
            {
                "id": event["id"],
                "name": event["name"],
                "start_time": event.get("start_time"),
                "sold": sold,
                "revenue_eur": stats["revenue"],
                "net_eur": stats["net_revenue"],
                "left_tickets": max(int(event.get("left_tickets", 0)), 0),
            }
        )
    rows.sort(key=lambda r: r["revenue_eur"], reverse=True)
    total["revenue_eur"] = round(total["revenue_eur"], 2)
    total["net_eur"] = round(total["net_eur"], 2)
    return {"totals": total, "events": rows}


# --------------------------------------------------------------------------- #
# Auth + app HTTP
# --------------------------------------------------------------------------- #
class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Exige « Authorization: Bearer <MCP_AUTH_TOKEN> » si un token est configuré."""

    async def dispatch(self, request: Request, call_next):
        if MCP_AUTH_TOKEN:
            header = request.headers.get("authorization", "")
            expected = f"Bearer {MCP_AUTH_TOKEN}"
            if header != expected:
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def build_app():
    security = None
    if MCP_PUBLIC_HOST:
        allowed = [MCP_PUBLIC_HOST, f"{MCP_HOST}:{MCP_PORT}", "127.0.0.1", "localhost"]
        security = TransportSecuritySettings(
            allowed_hosts=allowed,
            allowed_origins=[f"https://{MCP_PUBLIC_HOST}", "*"],
        )
    app = server.streamable_http_app(transport_security=security)
    app.add_middleware(BearerAuthMiddleware)
    return app


app = build_app()


if __name__ == "__main__":
    if not MCP_AUTH_TOKEN:
        print("⚠️  MCP_AUTH_TOKEN non défini : le serveur est OUVERT (aucune auth).")
    print(f"🚀 Shotgun MCP sur http://{MCP_HOST}:{MCP_PORT}/mcp")
    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT, log_level="info")
