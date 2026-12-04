"""Default JSON response class: every date-time goes out as ISO-8601 UTC with Z
(see app/core/timefmt.py for why and what is rewritten)."""

from typing import Any

from fastapi.responses import JSONResponse

from app.core.timefmt import normalize_payload


class UtcJSONResponse(JSONResponse):
    """JSONResponse that emits every date-time as ISO-8601 UTC with Z.

    FastAPI has already turned datetimes into strings (pydantic / jsonable_encoder)
    by the time render() runs, so the rewrite works on strings — which also covers
    `str(datetime)` values and varchar timestamp columns read from the database."""

    def render(self, content: Any) -> bytes:
        return super().render(normalize_payload(content))
