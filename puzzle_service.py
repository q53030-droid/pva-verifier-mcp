"""Build entry points shared by the local studio and the builder tool."""
import base64
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from puzzle_build import build_game, revise_game
from puzzle_render import render_game

DEFAULT_EXAMPLE = ("궤도 정비반", "progressive", 3, 42, "orbit")
PUBLIC_PLAYER = "https://q53030-droid.github.io/pva-verifier-mcp/"


def produce_game(title, difficulty, level_count, seed, theme):
    started = time.perf_counter()
    build = build_game(title=title, difficulty=difficulty, level_count=level_count, seed=seed, theme=theme)
    return _package(build, started)


def produce_revision(game, level, difficulty, seed):
    started = time.perf_counter()
    return _package(revise_game(game, level, difficulty, seed), started)


def _package(build, started):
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


def _player_address(fallback=""):
    player_url = os.environ.get("PVA_PLAYER_URL", fallback).strip()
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
    return player_url if hosted else None


def play_link(build, *, fallback=""):
    base = _player_address(fallback)
    if base is None:
        return None
    specification = (build["title"], build["difficulty"], len(build["levels"]), build["seed"], build["theme"])
    if "revision" not in build and specification == DEFAULT_EXAMPLE:
        return base + "#"
    game = {
        "title": build["title"], "theme": build["theme"],
        "levels": [{key: level[key] for key in ("name", "rows", "solution")} for level in build["levels"]],
    }
    if "revision" in build:
        game["start_level"] = build["revision"]["level"]
    encoded = json.dumps(game, ensure_ascii=False, separators=(",", ":")).encode()
    return base + "#game=" + base64.urlsafe_b64encode(encoded).decode().rstrip("=")


def game_from_link(link):
    """Read only games carried by the configured player link. No network request."""
    base = _player_address()
    if not base or not isinstance(link, str) or len(link) > len(base) + 50006:
        raise ValueError("사용한 플레이 링크를 확인하세요.")
    address, _, fragment = link.partition("#")
    if address != base:
        raise ValueError("제작한 게임의 플레이 링크가 필요합니다.")
    if not fragment:
        return json.loads(Path(__file__).with_name("puzzle_demo.json").read_text(encoding="utf-8"))
    if not re.fullmatch(r"game=[A-Za-z0-9_-]+", fragment):
        raise ValueError("게임 링크를 읽을 수 없습니다.")
    token = fragment[5:]
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        game = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("게임 링크를 읽을 수 없습니다.") from exc
    if not isinstance(game, dict):
        raise ValueError("게임 정보가 올바르지 않습니다.")
    # The initial view is a player preference, independent of the source boards.
    game.pop("start_level", None)
    return game


def builder_delivery(build):
    """Return the hosted delivery result with machine-readable run data."""
    url = play_link(build)
    delivery = {
        "status": "ready" if url else "player_unavailable",
        "difficulty": build["difficulty"],
        "theme": build["theme"],
        "seed": build["seed"],
        "play_url": url,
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
    if "revision" in build:
        delivery["revision"] = build["revision"]
    return delivery
