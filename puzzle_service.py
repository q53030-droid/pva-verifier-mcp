"""Build entry points shared by the local studio and the builder tool."""
import base64
import json
import os
import time

from puzzle_build import build_game
from puzzle_render import render_game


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
    """Only configured deployments advertise a hosted player."""
    player_url = os.environ.get("PVA_PLAYER_URL", "").strip()
    delivery = {k: v for k, v in build.items() if k not in ("levels", "html")}
    delivery["levels"] = [
        {"name": level["name"], "moves": len(level["solution"]), "pushes": level["pushes"],
         "states": level["states"], "attempts": level["attempts"]}
        for level in build["levels"]
    ]
    if player_url.startswith("https://") and "#" not in player_url:
        public_game = {
            "title": build["title"], "theme": build["theme"],
            "levels": [{key: level[key] for key in ("name", "rows", "solution")} for level in build["levels"]],
        }
        encoded = json.dumps(public_game, ensure_ascii=False, separators=(",", ":")).encode()
        token = base64.urlsafe_b64encode(encoded).decode().rstrip("=")
        delivery["play_url"] = player_url + "#game=" + token
    else:
        delivery["filename"] = "pva-puzzle.html"
        delivery["html"] = build["html"]
    return delivery
