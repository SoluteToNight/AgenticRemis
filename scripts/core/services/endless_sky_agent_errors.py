"""Stable business error type shared by the Endless Sky Agent surfaces.

Kept in its own module so the revision-save collaborator
(``endless_sky_agent_save``) and the Agent service can both raise the same
type without importing each other.  ``endless_sky_agent_service`` re-exports
it, so existing imports keep working.
"""
from __future__ import annotations

from typing import Any, Dict, Optional


class EndlessSkyAgentError(Exception):
    """Business error with a stable code, mapped to an HTTP detail."""

    def __init__(self, code: str, message: str, *, status_code: int = 400,
                 extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = dict(extra or {})


__all__ = ["EndlessSkyAgentError"]
