"""Validate, solve, and independently replay a bounded Sokoban board."""
from collections import deque


DIRECTIONS = (("U", -1, 0), ("D", 1, 0), ("L", 0, -1), ("R", 0, 1))


def _parse(rows):
    if (not isinstance(rows, (list, tuple)) or not 3 <= len(rows) <= 12
            or any(not isinstance(row, str) for row in rows)):
        raise ValueError("보드는 문자열 행 3~12개여야 합니다.")
    width = len(rows[0])
    if (not 3 <= width <= 12 or any(len(row) != width for row in rows)
            or any(row[0] != "#" or row[-1] != "#" for row in rows)
            or rows[0] != "#" * width or rows[-1] != "#" * width
            or any(char not in "# @$.*+" for row in rows for char in row)):
        raise ValueError("보드는 직사각형이어야 하며, 벽으로 둘러싸여야 합니다.")
    cells = [(r, c) for r, row in enumerate(rows) for c, value in enumerate(row) if value != "#"]
    indices = {cell: i for i, cell in enumerate(cells)}
    robots = [i for i, (r, c) in enumerate(cells) if rows[r][c] in "@+"]
    boxes = frozenset(i for i, (r, c) in enumerate(cells) if rows[r][c] in "$*")
    targets = frozenset(i for i, (r, c) in enumerate(cells) if rows[r][c] in ".*+")
    if len(robots) != 1 or not 1 <= len(boxes) == len(targets) <= 4:
        raise ValueError("로봇은 하나, 상자와 목표는 각각 같은 개수로 1~4개여야 합니다.")
    neighbors = [tuple(indices.get((r + dr, c + dc)) for _, dr, dc in DIRECTIONS) for r, c in cells]
    return (robots[0], boxes), targets, neighbors


def _step(state, direction, neighbors):
    robot, boxes = state
    adjacent = neighbors[robot][direction]
    if adjacent is None:
        return None
    if adjacent not in boxes:
        return (adjacent, boxes), False
    destination = neighbors[adjacent][direction]
    if destination is None or destination in boxes:
        return None
    return (adjacent, boxes - {adjacent} | {destination}), True


def _target_reachable(targets, neighbors):
    reachable = set(targets)
    queue = deque(sorted(targets))
    while queue:
        cell = queue.popleft()
        for direction, previous in enumerate(neighbors[cell]):
            if previous is None or previous in reachable:
                continue
            # The robot requires a floor cell behind the previous box position.
            if neighbors[previous][direction] is not None:
                reachable.add(previous)
                queue.append(previous)
    return reachable


def solve(rows, *, max_states=30_000, max_moves=80):
    """Return the shortest legal move sequence, or None within the search bounds."""
    initial, targets, neighbors = _parse(rows)
    reachable = _target_reachable(targets, neighbors)
    if not initial[1] <= reachable:
        return None
    parents = {initial: (None, "", False)}
    queue = deque([(initial, 0)])
    while queue:
        state, moves = queue.popleft()
        if state[1] == targets:
            path = []
            pushes = 0
            while parents[state][0] is not None:
                state, move, pushed = parents[state]
                path.append(move)
                pushes += pushed
            return {"solution": "".join(reversed(path)), "pushes": pushes, "states": len(parents)}
        if moves == max_moves:
            continue
        for direction, (move, _, _) in enumerate(DIRECTIONS):
            step = _step(state, direction, neighbors)
            if step is None:
                continue
            new_state, pushed = step
            if new_state in parents or (pushed and not new_state[1] <= reachable):
                continue
            if len(parents) >= max_states:
                return None
            parents[new_state] = (state, move, pushed)
            queue.append((new_state, moves + 1))
    return None


def replay(rows, solution):
    """Execute the supplied plan and return its observed solved status and pushes."""
    state, targets, neighbors = _parse(rows)
    directions = {move: i for i, (move, _, _) in enumerate(DIRECTIONS)}
    pushes = 0
    for move in solution:
        if move not in directions:
            raise ValueError("풀이에는 U, D, L, R만 사용할 수 있습니다.")
        step = _step(state, directions[move], neighbors)
        if step is None:
            raise ValueError("풀이에 실행할 수 없는 이동이 있습니다.")
        state, pushed = step
        pushes += pushed
    return {"solved": state[1] == targets, "pushes": pushes}
