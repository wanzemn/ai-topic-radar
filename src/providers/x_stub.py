from __future__ import annotations

from typing import List

from ..models import TopicItem
from .base import BaseFetcher


class XStubFetcher(BaseFetcher):
    """Placeholder provider for X (Twitter) to be wired to API or Browser later."""

    name = "x"

    def fetch(self) -> List[TopicItem]:
        x_cfg = self.config.get("x_twitter", {})
        if not x_cfg.get("enabled", False):
            return []
        print(
            "[x] XStubFetcher is enabled in config, but no live backend is wired yet. "
            "Implement API (TwitterAPI.io / Apify / Tavily) or Browser extraction here."
        )
        return []
