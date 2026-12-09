"""Plan, generate in parallel, and verify a reproducible Sokoban game."""
from concurrent.futures import ThreadPoolExecutor
from random import Random
from time import perf_counter
from unicodedata import category

from puzzle_solver import DIRECTIONS, replay, solve


# Board side, box count, minimum and maximum shortest-path moves, minimum pushes.
DIFFICULTIES = {
    "easy": (6, 1, 4, 11, 2),
    "standard": (7, 2, 12, 19, 3),
    "hard": (8, 3, 20, 40, 5),
}
THEMES = frozenset({"warehouse", "orbit", "garden"})
TIER_NAMES = {"easy": "입문", "standard": "표준", "hard": "도전"}
MAX_ATTEMPTS = 250


def _validate(title, difficulty, level_count, seed, theme):
    if not isinstance(title, str) or not title.strip() or len(title) > 60:
        raise ValueError("제목은 1~60자여야 합니다.")
    if any(category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in title):
        raise ValueError("제목에는 줄바꿈이나 제어 문자를 넣을 수 없습니다.")
    if not isinstance(difficulty, str) or (difficulty != "progressive" and difficulty not in DIFFICULTIES):
        raise ValueError("난이도는 progressive, easy, standard, hard 중 하나여야 합니다.")
    if type(level_count) is not int or not 1 <= level_count <= 5:
        raise ValueError("레벨 수는 1~5 사이의 정수여야 합니다.")
    if type(seed) is not int or not 0 <= seed <= 2_147_483_647:
        raise ValueError("시드는 0~2147483647 사이의 정수여야 합니다.")
    if not isinstance(theme, str) or theme not in THEMES:
        raise ValueError("테마는 warehouse, orbit, garden 중 하나여야 합니다.")


def _offset(cell, dr, dc):
    return cell[0] + dr, cell[1] + dc


def _candidate(random, side, box_count, max_moves):
    # Begin solved, then pull boxes while walking backwards along legal moves.
    interior = [(r, c) for r in range(1, side - 1) for c in range(1, side - 1)]
    middle = [(r, c) for r, c in interior if 1 < r < side - 2 and 1 < c < side - 2]
    targets = frozenset(random.sample(middle, box_count))
    wall_options = [cell for cell in interior if cell not in targets]
    walls = set(random.sample(wall_options, random.randint(0, side - 4)))
    floor = set(interior) - walls
    robot = random.choice(sorted(floor - targets))
    boxes = targets
    visits = {(robot, boxes): 1}
    for _ in range(random.randint(max_moves, 2 * max_moves)):
        options = []
        weights = []
        for _, dr, dc in DIRECTIONS:
            destination = _offset(robot, dr, dc)
            if destination not in floor or destination in boxes:
                continue
            behind = _offset(robot, -dr, -dc)
            walking = (destination, boxes)
            options.append(walking)
            weights.append(1 / (1 + visits.get(walking, 0)) ** 2)
            if behind in boxes:
                pulling = (destination, boxes - {behind} | {robot})
                options.append(pulling)
                weights.append(4 / (1 + visits.get(pulling, 0)) ** 2)
        if not options:
            break
        robot, boxes = random.choices(options, weights)[0]
        visits[(robot, boxes)] = visits.get((robot, boxes), 0) + 1
    result = []
    for row in range(side):
        chars = []
        for col in range(side):
            cell = row, col
            if cell not in floor:
                char = "#"
            elif cell == robot:
                char = "+" if cell in targets else "@"
            elif cell in boxes:
                char = "*" if cell in targets else "$"
            else:
                char = "." if cell in targets else " "
            chars.append(char)
        result.append("".join(chars))
    return result


def _trace(role, level, detail, started, ended, origin):
    return {
        "role": role, "level": level, "detail": detail,
        "started_ms": (started - origin) * 1000,
        "ended_ms": (ended - origin) * 1000,
    }


def _build_level(number, seed, difficulty, origin, excluded=frozenset()):
    random = Random(seed)
    side, box_count, min_moves, max_moves, min_pushes = DIFFICULTIES[difficulty]
    level_started = perf_counter()
    duplicates = unverified = out_of_band = 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = perf_counter()
        rows = _candidate(random, side, box_count, max_moves)
        generated = perf_counter()
        if tuple(rows) in excluded:
            duplicates += 1
            continue
        result = solve(rows, max_moves=max_moves)
        if result is None:
            unverified += 1
            continue
        if len(result["solution"]) < min_moves or result["pushes"] < min_pushes:
            out_of_band += 1
            continue
        observed = replay(rows, result["solution"])
        if not observed["solved"] or observed["pushes"] != result["pushes"]:
            raise RuntimeError("풀이를 다시 실행한 결과가 검증값과 일치하지 않습니다.")
        checked = perf_counter()
        level = {
            "name": f"레벨 {number} · {TIER_NAMES[difficulty]}", "difficulty": difficulty,
            "rows": rows, "attempts": attempt, **result,
        }
        tasks = [
            _trace(
                "level_job", number,
                f"후보 {attempt}개 · 미채택 {attempt - 1}개"
                f" (탐색 범위 내 풀이 없음 {unverified}, 난이도 기준 미달 {out_of_band}, 중복 {duplicates})",
                level_started, checked, origin,
            ),
            _trace("generator", number, f"{attempt}번째 후보 생성", started, generated, origin),
            _trace("solver_qa", number, f"최단 {len(result['solution'])}회 이동으로 풀이 재현", generated, checked, origin),
        ]
        return level, tasks
    raise RuntimeError(f"레벨 {number}의 난이도 범위에 맞는 퍼즐을 만들지 못했습니다. 다른 시드로 다시 시도해 주세요.")


def build_game(title: str, difficulty: str, level_count: int, seed: int, theme: str = "warehouse") -> dict:
    """Build 1–5 levels. Difficulty counts verified shortest legal robot moves."""
    origin = perf_counter()
    _validate(title, difficulty, level_count, seed, theme)
    if difficulty == "progressive":
        difficulties = ["easy"] if level_count == 1 else ["easy"] + ["standard"] * (level_count - 2) + ["hard"]
    else:
        difficulties = [difficulty] * level_count
    random = Random(seed)
    seeds = [random.getrandbits(64) for _ in range(level_count)]
    sequence = " → ".join(TIER_NAMES[tier] for tier in difficulties)
    tasks = [_trace("planner", 0, f"{sequence} 순서와 레벨별 시드 배정", origin, perf_counter(), origin)]
    with ThreadPoolExecutor(max_workers=min(4, level_count)) as executor:
        jobs = [executor.submit(_build_level, number, level_seed, tier, origin)
                for number, (level_seed, tier) in enumerate(zip(seeds, difficulties), 1)]
        built_levels = [job.result() for job in jobs]
    levels = []
    layouts = set()
    for number, (level, level_tasks) in enumerate(built_levels, 1):
        if tuple(level["rows"]) in layouts:
            tasks.extend(level_tasks[:1])
            tasks[-1]["detail"] += " · 다른 레벨과 보드가 같아 다시 생성"
            previous_attempts = level["attempts"]
            level, level_tasks = _build_level(number, random.getrandbits(64), level["difficulty"], origin, layouts)
            level["attempts"] += previous_attempts
        levels.append(level)
        layouts.add(tuple(level["rows"]))
        tasks.extend(level_tasks)
    return {"title": title.strip(), "difficulty": difficulty, "seed": seed, "theme": theme,
            "levels": levels, "tasks": tasks}
