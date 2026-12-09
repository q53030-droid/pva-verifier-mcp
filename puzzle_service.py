"""Build entry points shared by the local studio and the builder tool."""
import base64
import json
import os
import time
from urllib.parse import urlsplit

from puzzle_build import build_game
from puzzle_render import render_game

DEFAULT_EXAMPLE = ("궤도 정비반", "progressive", 3, 42, "orbit")


def produce_game(title, difficulty, level_count, seed, theme):
    started = time.perf_counter()
    build = build_game(title=title, difficulty=difficulty, level_count=level_count, seed=seed, theme=theme)
    pack_started = (time.perf_counter() - started) * 1000
    html = render_game(build)
    build["tasks"].append({
        "role": "package",
        "level": 0,
        "detail": f"검증한 {len(build['levels'])}개 보드를 오프라인 HTML로 묶었습니다.",
        "started_ms": round(pack_started, 3),
        "ended_ms": round((time.perf_counter() - started) * 1000, 3),
    })
    return {**build, "html": html}


def builder_delivery(build):
    """Return the hosted delivery result with machine-readable run data."""
    player_url = os.environ.get("PVA_PLAYER_URL", "").strip()
    try:
        parsed_url = urlsplit(player_url)
        # A deployment setting is copied into a public chat response. It must be
        # a reusable page address, never a signed URL or a URL with credentials.
        hosted = (
            parsed_url.scheme == "https" and bool(parsed_url.hostname)
            and parsed_url.username is None and parsed_url.port != 0
            and not any(char in player_url for char in "?#\\")
            and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in player_url)
        )
    except ValueError:
        hosted = False
    delivery = {
        "status": "ready" if hosted else "player_unavailable",
        "difficulty": build["difficulty"],
        "theme": build["theme"],
        "seed": build["seed"],
        "play_url": None,
    }
    delivery["levels"] = [
        {"level": number, "difficulty": level["difficulty"], "moves": len(level["solution"]),
         "pushes": level["pushes"], "states": level["states"], "attempts": level["attempts"]}
        for number, level in enumerate(build["levels"], 1)
    ]
    delivery["tasks"] = [
        {key: task[key] for key in ("role", "level", "started_ms", "ended_ms")}
        for task in build["tasks"]
    ]
    if hosted:
        specification = (build["title"], build["difficulty"], len(build["levels"]), build["seed"], build["theme"])
        if specification == DEFAULT_EXAMPLE:
            delivery["play_url"] = player_url + "#"
            return delivery
        public_game = {
            "title": build["title"], "theme": build["theme"],
            "levels": [{key: level[key] for key in ("name", "rows", "solution")} for level in build["levels"]],
        }
        encoded = json.dumps(public_game, ensure_ascii=False, separators=(",", ":")).encode()
        token = base64.urlsafe_b64encode(encoded).decode().rstrip("=")
        delivery["play_url"] = player_url + "#game=" + token
    return delivery
