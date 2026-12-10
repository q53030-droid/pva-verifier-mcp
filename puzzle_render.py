"""Render a self-contained, offline puzzle player."""

import json
from pathlib import Path

_TEMPLATE = Path(__file__).with_name("puzzle_player.html")
_PLACEHOLDER = "__PUZZLE_DATA__"


def render_game(build: dict) -> str:
    player_data = {
        key: build[key]
        for key in ("title", "difficulty", "seed", "theme", "levels")
    }
    if "revision" in build:
        player_data["start_level"] = build["revision"]["level"]
    data = json.dumps(player_data, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    # Protect the script element boundary even if a title contains markup.
    data = data.replace("<", r"\u003c")
    return _TEMPLATE.read_text(encoding="utf-8").replace(_PLACEHOLDER, data, 1)
