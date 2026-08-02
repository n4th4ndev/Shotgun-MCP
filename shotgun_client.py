"""Client asynchrone pour l'API Shotgun (organisateur).

Fournit la liste des événements et des statistiques de ventes agrégées
(billets, revenus, revenu net après frais, remboursement potentiel, audience).
Aucune donnée personnelle n'est renvoyée : tout est agrégé.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

REQUEST_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
EVENTS_CACHE_TTL = 30
EVENT_STATS_CACHE_TTL = 15
MAX_HTTP_RETRIES = 3
DEFAULT_EVENT_DURATION_H = 8


class ShotgunAPIError(Exception):
    """Erreur remontée par l'API Shotgun (message lisible pour l'appelant)."""


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_ended_event(event: dict[str, Any]) -> bool:
    """Terminé une fois l'heure de fin passée (ou début + durée par défaut)."""
    end = parse_dt(event.get("end_time"))
    if end is None:
        start = parse_dt(event.get("start_time"))
        if start is None:
            return False
        end = start + timedelta(hours=DEFAULT_EVENT_DURATION_H)
    return end < datetime.now(timezone.utc)


class ShotgunClient:
    def __init__(self, token: str, organizer_id: str):
        if not token or not organizer_id:
            raise ValueError("SHOTGUN_TOKEN et SHOTGUN_ORGANIZER_ID sont requis")
        self.token = token
        self.organizer_id = organizer_id
        self.events_api = (
            f"https://smartboard-api.shotgun.live/api/shotgun/organizers/{organizer_id}/events"
        )
        self.tickets_api = "https://api.shotgun.live/tickets"
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=REQUEST_TIMEOUT,
        )
        self._events_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._stats_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._events_lock = asyncio.Lock()
        self._stats_locks: dict[str, asyncio.Lock] = {}

    async def close(self) -> None:
        await self.client.aclose()

    async def _request_json(self, url: str, params: dict[str, Any] | None, operation: str) -> dict[str, Any]:
        delay = 1.0
        for attempt in range(1, MAX_HTTP_RETRIES + 1):
            try:
                response = await self.client.get(url, params=params)
                if response.status_code == 429:
                    retry_after = float(response.headers.get("Retry-After", delay))
                    await asyncio.sleep(min(retry_after, 10))
                    delay *= 2
                    continue
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                raise ShotgunAPIError(
                    f"Échec {operation} : HTTP {exc.response.status_code}"
                ) from exc
            except httpx.HTTPError as exc:
                if attempt == MAX_HTTP_RETRIES:
                    raise ShotgunAPIError(f"Échec {operation} : {exc}") from exc
                await asyncio.sleep(delay)
                delay *= 2
        raise ShotgunAPIError(f"Échec {operation} après {MAX_HTTP_RETRIES} tentatives")

    async def get_events(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force_refresh and self._events_cache and self._events_cache[0] > now:
            return self._events_cache[1]

        async with self._events_lock:
            now = time.monotonic()
            if not force_refresh and self._events_cache and self._events_cache[0] > now:
                return self._events_cache[1]

            payload = await self._request_json(
                self.events_api, {"key": self.token, "limit": 100}, "récupération des événements"
            )

            events = []
            for event in payload.get("data", []):
                if event.get("cancelledAt"):
                    continue
                if not event.get("publishedAt") or not event.get("launchedAt"):
                    continue
                slug = event.get("slug")
                organizer = event.get("organizer") or {}
                events.append(
                    {
                        "id": event["id"],
                        "name": event["name"],
                        "start_time": event.get("startTime"),
                        "end_time": event.get("endTime"),
                        "left_tickets": event.get("leftTicketsCount", 0),
                        "visibility": event.get("visibility"),
                        "slug": slug,
                        "url": event.get("url") or (f"https://shotgun.live/events/{slug}" if slug else None),
                        "cover_url": event.get("coverUrl") or event.get("coverThumbnailUrl"),
                        "venue": (event.get("geolocation") or {}).get("venue"),
                        "organizer_name": organizer.get("name"),
                        "deal_quotas": {
                            deal["name"]: deal.get("quantity")
                            for deal in (event.get("deals") or [])
                            if deal.get("name") and deal.get("quantity")
                        },
                    }
                )

            events.sort(key=lambda item: parse_dt(item.get("start_time")) or datetime.max.replace(tzinfo=timezone.utc))
            self._events_cache = (time.monotonic() + EVENTS_CACHE_TTL, events)
            return events

    async def get_active_events(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        return [e for e in await self.get_events(force_refresh) if not is_ended_event(e)]

    async def get_past_events(self, force_refresh: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        past = [e for e in await self.get_events(force_refresh) if is_ended_event(e)]
        past.sort(key=lambda e: parse_dt(e.get("start_time")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        return past[:limit]

    async def find_event(self, query: str) -> dict[str, Any] | None:
        q = (query or "").strip().lower()
        if not q:
            return None
        events = await self.get_events()
        for event in events:
            if q == str(event["id"]) or q == (event.get("slug") or "").lower():
                return event
        for event in events:
            if q in (event.get("name") or "").lower():
                return event
        return None

    async def get_event_stats(self, event_id: str, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        cached = self._stats_cache.get(event_id)
        if not force_refresh and cached and cached[0] > now:
            return cached[1]

        lock = self._stats_locks.setdefault(event_id, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            cached = self._stats_cache.get(event_id)
            if not force_refresh and cached and cached[0] > now:
                return cached[1]

            stats: dict[str, Any] = {
                "total": 0,
                "valid": 0,
                "scanned": 0,
                "canceled": 0,
                "revenue": 0.0,
                "paid_sold": 0,
                "paid_scanned": 0,
                "by_deal": {},
                "by_gender": {"female": 0, "male": 0, "other": 0},
                "by_city": {},
                "sold_last_1h": 0,
                "sold_last_24h": 0,
                "service_fees": 0.0,
                "net_revenue": 0.0,
                "refundable_revenue": 0.0,
                "pages": 0,
            }
            now_utc = datetime.now(timezone.utc)

            next_url: str | None = self.tickets_api
            params: dict[str, Any] | None = {
                "organizer_id": self.organizer_id,
                "event_id": event_id,
                "limit": 100,
                "include_cohosted_events": "true",
            }

            while next_url:
                payload = await self._request_json(next_url, params, f"récupération des billets ({event_id})")
                stats["pages"] += 1
                for ticket in payload.get("data", []):
                    stats["total"] += 1
                    status = ticket.get("ticket_status")
                    deal_title = ticket.get("deal_title") or "Sans nom"
                    deal_price = float(ticket.get("deal_price", 0) or 0) / 100
                    deal_stats = stats["by_deal"].setdefault(deal_title, {"sold": 0, "revenue": 0.0})

                    # L'API garde ticket_status="valid" même après scan : le scan
                    # se détecte via ticket_scanned_at. Le statut "resold" (revente)
                    # est ignoré pour ne pas compter l'admission en double.
                    is_attendee = status in {"valid", "scanned"}
                    is_scanned = status == "scanned" or bool(ticket.get("ticket_scanned_at"))

                    if is_attendee:
                        if is_scanned:
                            stats["scanned"] += 1
                        else:
                            stats["valid"] += 1
                        stats["revenue"] += deal_price
                        deal_stats["sold"] += 1
                        deal_stats["revenue"] += deal_price
                        stats["service_fees"] += float(ticket.get("deal_service_fee", 0) or 0) / 100
                        if deal_price > 0:
                            stats["paid_sold"] += 1
                            if is_scanned:
                                stats["paid_scanned"] += 1
                            else:
                                stats["refundable_revenue"] += deal_price

                        gender = (ticket.get("contact_gender") or "").lower()
                        stats["by_gender"][gender if gender in ("female", "male") else "other"] += 1

                        city = (ticket.get("contact_locality") or "").strip()
                        if city:
                            stats["by_city"][city] = stats["by_city"].get(city, 0) + 1

                        ordered = parse_dt(ticket.get("ordered_at"))
                        if ordered is not None:
                            if ordered.tzinfo is None:
                                ordered = ordered.replace(tzinfo=timezone.utc)
                            age = (now_utc - ordered).total_seconds()
                            if 0 <= age <= 3600:
                                stats["sold_last_1h"] += 1
                            if 0 <= age <= 86400:
                                stats["sold_last_24h"] += 1
                    elif status in {"canceled", "refunded"}:
                        stats["canceled"] += 1

                next_url = payload.get("pagination", {}).get("next")
                params = None

            stats["revenue"] = round(stats["revenue"], 2)
            stats["service_fees"] = round(stats["service_fees"], 2)
            stats["net_revenue"] = round(stats["revenue"] - stats["service_fees"], 2)
            stats["refundable_revenue"] = round(stats["refundable_revenue"], 2)
            for deal in stats["by_deal"].values():
                deal["revenue"] = round(deal["revenue"], 2)

            self._stats_cache[event_id] = (time.monotonic() + EVENT_STATS_CACHE_TTL, stats)
            return stats
