"""Routes of the weekly review of the world map (session and CSRF like every route, nothing private).

Most Macs have no map: they get a 404, and no file is created. The app never depends on the map's code: nothing of
`goulot.atlas` is imported before a request asks for it, and whatever goes wrong there stays in these routes. Names,
addresses and notes are data: returned as strings, shown as text."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from goulot.api.context import AppContext
from goulot.db.connection import Database

log = logging.getLogger("goulot.api")

NO_MAP = "Pas de carte sur ce Mac."
UNAVAILABLE = "La carte ne répond pas : réessayez dans un instant."
MAX_ID = 2**62  # SQLite's integers are 64 bits


class AnswerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["ok", "error", "unsure"]
    capacity_id: int | None = Field(default=None, ge=1, le=MAX_ID)
    note: str = Field(default="", max_length=500)


def build_atlas_router(ctx: AppContext) -> APIRouter:
    router = APIRouter(prefix="/api/atlas")
    opening = threading.Lock()  # two requests must not apply a pending migration at once

    @contextmanager
    def the_map() -> Iterator[tuple[Any, Database]]:
        """(`goulot.atlas.review`, the map's base)."""
        if not ctx.settings.atlas_db_path.exists():
            raise HTTPException(404, NO_MAP)
        try:
            from goulot.atlas import review, store
        except Exception as exc:
            log.warning("map code unavailable: %s", type(exc).__name__)
            raise HTTPException(404, NO_MAP) from None
        try:
            with opening:
                db = store.open_db(ctx.settings)
            yield review, db
        except HTTPException:
            raise
        except Exception as exc:  # a locked or damaged base: the answer is not recorded, the screen keeps the card
            log.warning("map base unavailable: %s", type(exc).__name__)
            raise HTTPException(503, UNAVAILABLE) from None

    @router.get("/review")
    def review_of_the_week() -> dict[str, Any]:
        with the_map() as (review, db):
            week = review.current_week(ctx.clock)
            with db.connect() as conn:
                found: dict[str, Any] = review.week_review(conn, week)
            if not found["sites"]:  # the only write of this route
                with db.transaction() as conn:
                    review.draw_week(conn, week)
                    found = review.week_review(conn, week)
            return found

    @router.post("/review/{review_id}")
    def answer(body: AnswerBody, review_id: int = Path(ge=1, le=MAX_ID)) -> dict[str, bool]:
        with the_map() as (review, db):
            try:
                with db.transaction() as conn:
                    review.answer(conn, review_id, body.verdict, body.capacity_id, body.note,
                                  datetime.fromtimestamp(ctx.clock.time(), UTC))
            except review.UnknownCard:
                raise HTTPException(404, "Fiche introuvable.") from None
            except review.AlreadyAnswered:
                raise HTTPException(409, "Déjà répondu.") from None
            except review.WrongCapacity:
                raise HTTPException(422, "Cette capacité n'est pas celle de ce site.") from None
        return {"ok": True}

    return router
