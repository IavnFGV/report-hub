"""Per-application archive adapters."""

from __future__ import annotations

from ..analysis import Adapter
from .video_descriptor import VideoDescriptorAdapter

_ADAPTERS: dict[str, Adapter] = {
    "video-descriptor": VideoDescriptorAdapter(),
}


def get_adapter(app_id: str) -> Adapter | None:
    return _ADAPTERS.get(app_id)
