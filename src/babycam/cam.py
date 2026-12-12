"""Toolpath planning and GRBL output."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace

from shapely.geometry import Polygon

from .model import Contour, Job, Operation, Point, ReferencePath, Tool
from .path_edits import (add_dogbones, dogbone_candidates, lengths, nearest_on_path,
                         place_tabs, point_at, split_for_tabs, validate_tab_centers)


class CAMError(ValueError):
    """A job cannot produce a safe, complete program."""


@dataclass(frozen=True)
class PlannedPath:
    operation: Operation
    points: tuple[Point, ...]
    target_depth: float | None
    tabs: tuple[float, ...] = ()
    tab_width: float = 0.0
    dogbones: tuple[Point, ...] = ()


@dataclass(frozen=True)
class Move:
    kind: str  # G0 | G1
    x: float | None = None
    y: float | None = None
    z: float | None = None
    feed: float | None = None


@dataclass(frozen=True)
class Program:
    paths: tuple[PlannedPath, ...]
    moves: tuple[Move, ...]
    warnings: tuple[str, ...]
    bounds: tuple[float, float, float, float, float, float]
    tool: Tool | None = None


DRILL_DIAMETER_TOLERANCE_MM = 0.05


def number(value: float) -> str:
    return f"{value:.5f}".rstrip("0").rstrip(".") or "0"


def _positive(value: float | None, label: str) -> float:
    if value is None or not math.isfinite(value) or value <= 0:
        raise CAMError(f"Enter a positive {label}.")
    return value


def _operation_tool(job: Job, operation: Operation) -> Tool:
    tool = job.tool_for(operation)
    kind = "drill" if operation.kind == "drill" else "endmill"
    if tool is None or tool.kind != kind:
        label = "a drill bit" if kind == "drill" else "an endmill"
        raise CAMError(f"Assign {label} to the {operation.label} operation.")
    return tool


def _signed_area(points: list[Point]) -> float:
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(points, points[1:])) / 2


def _start_on_long_edge(points: list[Point]) -> tuple[Point, ...]:
    # Start away from tight corners and the many short segments of round offsets.
    index = max(range(len(points) - 1), key=lambda i: math.dist(points[i], points[i + 1]))
    a, b = points[index], points[index + 1]
    middle = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    return tuple([middle] + points[index + 1:-1] + points[:index + 1] + [middle])


def dogbone_centers(job: Job, operation: Operation, *, include_suppressed: bool = False) -> tuple[Point, ...]:
    if not operation.dogbones or job.drawing is None:
        return ()
    contour = next((c for c in job.drawing.contours if c.id == operation.contour_id), None)
    if contour is None:
        raise CAMError("Dogbone contour no longer exists.")
    min_x, min_y, _, _ = job.drawing.bounds
    placed = tuple((x - min_x + job.setup.offset_x, y - min_y + job.setup.offset_y)
                   for x, y in contour.points)
    _positive(_operation_tool(job, operation).diameter, "endmill diameter")
    clearance = job.setup.dogbone_clearance
    if not math.isfinite(clearance) or clearance < 0:
        raise CAMError("Dogbone extra clearance cannot be negative.")
    candidates = dogbone_candidates(placed, operation.side, clearance)
    return candidates if include_suppressed else tuple(
        p for i, p in enumerate(candidates) if i not in operation.suppressed_dogbones)


def _source_geometry(job: Job, operation: Operation) -> Contour | ReferencePath:
    drawing = job.drawing
    if drawing is None:
        raise CAMError("Load a DXF first.")
    geometry = next((item for item in drawing.geometry() if item.id == operation.contour_id), None)
    if geometry is None:
        raise CAMError(f"DXF geometry {operation.contour_id} no longer exists.")
    if geometry.error:
        raise CAMError(f"{geometry.layer}: {geometry.error}.")
    return geometry


def _placed_path(job: Job, points: tuple[Point, ...]) -> tuple[Point, ...]:
    min_x, min_y, _, _ = job.drawing.bounds
    return tuple((x - min_x + job.setup.offset_x, y - min_y + job.setup.offset_y)
                 for x, y in points)


def _source_contour_path(job: Job, operation: Operation) -> tuple[Point, ...]:
    geometry = _source_geometry(job, operation)
    if not isinstance(geometry, Contour):
        raise CAMError("Inside and Outside cuts need a closed contour.")
    return _placed_path(job, geometry.points)


def profile_path(job: Job, operation: Operation) -> tuple[Point, ...]:
    points = list(_source_contour_path(job, operation))
    contour_layer = next(c.layer for c in job.drawing.contours if c.id == operation.contour_id)
    diameter = _positive(_operation_tool(job, operation).diameter, "endmill diameter")
    if operation.side not in {"inside", "outside"}:
        raise CAMError("Choose Inside or Outside for each cut.")
    polygon = Polygon(points)
    if not polygon.is_valid or polygon.area <= 1e-8:
        raise CAMError(f"{contour_layer} has invalid closed geometry.")
    signed_radius = diameter / 2 * (1 if operation.side == "outside" else -1)
    radius = diameter / 2
    # Bound the round-corner chord error to about 0.02 mm even for large bits.
    chord_tolerance = min(0.02, radius / 2)
    quarter_segments = max(8, math.ceil(math.pi / (4 * math.acos(1 - chord_tolerance / radius))))
    offset = polygon.buffer(signed_radius, quad_segs=quarter_segments, join_style="round")
    if offset.is_empty or offset.geom_type != "Polygon" or offset.interiors:
        raise CAMError(f"{contour_layer} cannot fit a {number(diameter)} mm {operation.side} profile.")
    ring = list(offset.exterior.coords)
    if len(ring) < 4:
        raise CAMError(f"{contour_layer} offset has too few points.")
    climb = operation.direction == "climb"
    if operation.direction not in {"climb", "conventional"}:
        raise CAMError("Choose Climb or Conventional cut direction.")
    wants_ccw = (operation.side == "inside") == climb
    if (_signed_area(ring) > 0) != wants_ccw:
        ring.reverse()
    path = _start_on_long_edge(ring)
    if operation.dogbones:
        try:
            path = add_dogbones(path, dogbone_centers(job, operation), radius)
        except ValueError as exc:
            raise CAMError(str(exc)) from exc
    return path


def _tab_settings(job: Job, operation: Operation) -> tuple[float, int, int, float]:
    width = operation.tab_width if operation.tab_width is not None else job.setup.tab_width
    if width is None:
        width = _positive(job.setup.thickness, "measured stock thickness")
    width = _positive(width, "tab width")
    minimum = operation.tab_min if operation.tab_min is not None else job.setup.tab_min
    maximum = operation.tab_max if operation.tab_max is not None else job.setup.tab_max
    rise = operation.tab_rise if operation.tab_rise is not None else job.setup.tab_rise
    if not math.isfinite(rise) or not 0 < rise <= 100:
        raise CAMError("Tab rise must be greater than 0% and at most 100%.")
    return width, minimum, maximum, rise


def tab_anchors_from_positions(job: Job, operation: Operation, path: tuple[Point, ...],
                               positions: tuple[float, ...]) -> tuple[Point, ...]:
    """Anchor tab locations to the source contour in DXF-local coordinates."""
    source = _source_contour_path(job, operation)
    distances = lengths(path)
    result = []
    for position in positions:
        center = point_at(path, distances, position)
        _, foot, _ = nearest_on_path(source, center)
        result.append((foot[0] - job.setup.offset_x, foot[1] - job.setup.offset_y))
    return tuple(result)


def _positions_from_tab_anchors(job: Job, path: tuple[Point, ...],
                                anchors: tuple[Point, ...], radius: float) -> tuple[float, ...]:
    result = []
    for anchor in anchors:
        placed = (anchor[0] + job.setup.offset_x, anchor[1] + job.setup.offset_y)
        position, _, distance = nearest_on_path(path, placed)
        if distance > radius + 0.25:
            raise CAMError("A tab no longer fits this cutter path; clear or reposition it.")
        result.append(position)
    return tuple(result)


def auto_tab_anchors(job: Job, operation: Operation) -> tuple[Point, ...]:
    """Preserve existing tabs, then add valid ones until the maximum or no space remains."""
    current = planned_path(job, operation, None)
    width, minimum, maximum, _ = _tab_settings(job, operation)
    radius = _positive(_operation_tool(job, operation).diameter, "endmill diameter") / 2
    try:
        positions = place_tabs(current.points, width, minimum, maximum, radius,
                               current.dogbones, current.tabs)
        anchors = tab_anchors_from_positions(job, operation, current.points, positions)
        planned_path(job, replace(operation, tabs=True, tab_anchors=anchors), None)
    except ValueError as exc:
        raise CAMError(str(exc)) from exc
    return anchors


def toggled_manual_tab_anchors(job: Job, operation: Operation, click: Point) -> tuple[Point, ...]:
    """Toggle a tab at a cutter-centerline click, without automatic count limits."""
    current = planned_path(job, operation, None)
    width, _, _, _ = _tab_settings(job, operation)
    radius = _positive(_operation_tool(job, operation).diameter, "endmill diameter") / 2
    position, _, distance = nearest_on_path(current.points, click)
    if distance > 0.5:
        raise CAMError("Click close to the selected cut's centerline to place a tab.")
    anchors = (operation.tab_anchors if operation.tab_anchors is not None else
               tab_anchors_from_positions(job, operation, current.points, current.tabs))
    existing = _positions_from_tab_anchors(job, current.points, anchors, radius)
    perimeter = lengths(current.points)[-1]
    remove = next((i for i, center in enumerate(existing)
                   if min(abs(position - center), perimeter - abs(position - center))
                   <= width / 2 + 0.5), None)
    if remove is not None:
        updated = anchors[:remove] + anchors[remove + 1:]
    else:
        updated = anchors + tab_anchors_from_positions(job, operation, current.points, (position,))
    planned_path(job, replace(operation, tabs=bool(updated), tab_anchors=updated), None)
    return updated


def planned_path(job: Job, operation: Operation, depth: float | None) -> PlannedPath:
    tool = _operation_tool(job, operation)
    if operation.kind == "drill":
        geometry = _source_geometry(job, operation)
        if (not isinstance(geometry, Contour) or geometry.circle_center is None
                or geometry.circle_diameter is None):
            raise CAMError("Drill needs a DXF circle to locate the hole center.")
        _positive(tool.diameter, "drill bit diameter")
        return PlannedPath(operation, _placed_path(job, (geometry.circle_center,)), depth)
    if operation.kind == "follow":
        geometry = _source_geometry(job, operation)
        _positive(tool.diameter, "endmill diameter")
        points = _placed_path(job, geometry.points)
        return PlannedPath(operation, points[::-1] if operation.reverse else points, depth)
    if operation.kind != "profile":
        raise CAMError("Unknown cut type.")
    points = profile_path(job, operation)
    centers = dogbone_centers(job, operation)
    if not operation.tabs:
        return PlannedPath(operation, points, depth, dogbones=centers)
    width, minimum, maximum, _ = _tab_settings(job, operation)
    radius = _positive(tool.diameter, "endmill diameter") / 2
    try:
        if operation.tab_anchors is None:
            tabs = place_tabs(points, width, minimum, maximum, radius, centers)
        else:
            tabs = _positions_from_tab_anchors(job, points, operation.tab_anchors, radius)
            validate_tab_centers(points, tabs, width, radius, centers)
    except ValueError as exc:
        raise CAMError(str(exc)) from exc
    return PlannedPath(operation, points, depth, tuple(sorted(tabs)), width, centers)


def target_depth(job: Job, operation: Operation) -> float:
    if operation.depth_mode == "through":
        return _positive(job.setup.thickness, "measured stock thickness") + job.setup.through_allowance
    if operation.depth_mode == "depth":
        return _positive(operation.depth, "cut depth")
    raise CAMError("Select Through or To depth for every cut.")


def preview_paths(job: Job) -> tuple[list[PlannedPath], list[str]]:
    """Return valid paths even while the rest of the job is incomplete."""
    result: list[PlannedPath] = []
    errors: list[str] = []
    for operation in sorted(job.operations, key=lambda op: op.side == "outside"):
        try:
            try:
                depth = target_depth(job, operation)
            except CAMError:
                depth = None
            result.append(planned_path(job, operation, depth))
        except CAMError as exc:
            errors.append(str(exc))
    return result, errors


def _depths(total: float, stepdown: float) -> list[float]:
    return [min(total, i * stepdown) for i in range(1, math.ceil(total / stepdown) + 1)]


def plan_programs(job: Job) -> tuple[Program, ...]:
    if job.drawing is None:
        raise CAMError("Load a DXF first.")
    if not job.operations:
        raise CAMError("Assign at least one cut.")
    groups: dict[int, list[Operation]] = {}
    tools: dict[int, Tool] = {}
    for operation in job.operations:
        tools[operation.tool_id] = _operation_tool(job, operation)
        groups.setdefault(operation.tool_id, []).append(operation)
    if len({tool.number for tool in tools.values()}) != len(tools):
        raise CAMError("Give each tool used in the job a different tool number.")
    return tuple(_plan_tool_program(job, tools[tool_id], operations)
                 for tool_id, operations in sorted(groups.items(), key=lambda group: tools[group[0]].number))


def plan_program(job: Job) -> Program:
    programs = plan_programs(job)
    if len(programs) != 1:
        raise CAMError("The job uses multiple tools. Export a program for each tool.")
    return programs[0]


def _plan_tool_program(job: Job, tool: Tool, operations: list[Operation]) -> Program:
    thickness = _positive(job.setup.thickness, "measured stock thickness")
    safe_z = _positive(job.setup.safe_z, "safe Z above stock")
    if job.setup.stock_width is not None:
        _positive(job.setup.stock_width, "stock width")
    if job.setup.stock_height is not None:
        _positive(job.setup.stock_height, "stock height")
    if job.setup.through_allowance < 0 or not math.isfinite(job.setup.through_allowance):
        raise CAMError("Cut-through allowance cannot be negative.")
    if job.setup.spindle_delay < 0 or not math.isfinite(job.setup.spindle_delay):
        raise CAMError("Spindle delay cannot be negative.")
    drilling = tool.kind == "drill"
    tool_label = "drill bit" if drilling else "endmill"
    if not tool.name.strip() or tool.number < 1:
        raise CAMError(f"Enter a {tool_label} name and positive tool number.")
    diameter = _positive(tool.diameter, f"{tool_label} diameter")
    plunge = _positive(tool.plunge, "plunge feed")
    _positive(tool.rpm, "spindle RPM")
    if drilling:
        if float(number(safe_z)) <= 0:
            raise CAMError("Safe Z must round to a positive height in the exported G-code.")
        stepdown = _positive(tool.peck_depth, "peck depth")
        if float(number(stepdown)) <= 0:
            raise CAMError("Peck depth is too small for the exported G-code precision.")
        feed = None
    else:
        stepdown = _positive(tool.stepdown, "stepdown")
        feed = _positive(tool.feed, "cut feed")
        if not tool.can_plunge:
            raise CAMError("This endmill cannot plunge; milling cuts need a plunging endmill.")
    if tool.cutting_length is not None:
        _positive(tool.cutting_length, "usable cutting length")

    # Stable order: inner features first, outside profiles last.
    paths: list[PlannedPath] = []
    warnings: list[str] = []
    for operation in sorted(operations, key=lambda op: op.side == "outside"):
        depth = target_depth(job, operation)
        if drilling and float(number(depth)) <= 0:
            raise CAMError("Hole depth is too small for the exported G-code precision.")
        if tool.cutting_length is not None and depth > tool.cutting_length + 1e-8:
            raise CAMError(f"Cut depth {number(depth)} mm exceeds the {tool_label}'s usable cutting length.")
        paths.append(planned_path(job, operation, depth))
        if drilling:
            circle = _source_geometry(job, operation)
            if abs(circle.circle_diameter - diameter) > DRILL_DIAMETER_TOLERANCE_MM + 1e-8:
                warnings.append(f"{circle.layer} circle {circle.id} is {number(circle.circle_diameter)} mm. "
                                f"T{tool.number} drills a {number(diameter)} mm hole at its center.")

    if tool.cutting_length is None:
        warnings.append(f"Usable cutting length is not set for T{tool.number} {tool.name}.")
    min_x = min(x for path in paths for x, _ in path.points)
    max_x = max(x for path in paths for x, _ in path.points)
    min_y = min(y for path in paths for _, y in path.points)
    max_y = max(y for path in paths for _, y in path.points)
    if min_x < -1e-8 or min_y < -1e-8:
        warnings.append("Cutter path extends into negative XY; check the DXF offset or "
                        "work origin before export.")
    if job.setup.stock_width is not None and max_x > job.setup.stock_width + 1e-8:
        warnings.append("Cutter path extends past the entered stock width; check stock "
                        "size or DXF placement.")
    if job.setup.stock_height is not None and max_y > job.setup.stock_height + 1e-8:
        warnings.append("Cutter path extends past the entered stock height; check stock "
                        "size or DXF placement.")
    if any(path.target_depth > thickness + 1e-8 and path.operation.depth_mode != "through"
           for path in paths):
        warnings.append("A To depth cut extends below measured stock thickness; check "
                        "cut depth and stock thickness.")

    moves: list[Move] = [Move("G0", z=safe_z)]
    for path in paths:
        start_x, start_y = path.points[0]
        if drilling:
            moves.append(Move("G0", x=start_x, y=start_y))
            # Distinct model depths can round to the same machine depth.
            pecks = dict.fromkeys(float(number(depth)) for depth in _depths(path.target_depth, stepdown))
            for depth in pecks:
                moves.append(Move("G1", z=-depth, feed=plunge))
                moves.append(Move("G0", z=safe_z))
            continue
        segments = split_for_tabs(path.points, path.tabs, path.tab_width) if path.tabs else ()
        rise = path.operation.tab_rise if path.operation.tab_rise is not None else job.setup.tab_rise
        nominal = thickness if path.operation.depth_mode == "through" else path.target_depth
        tab_depth = nominal * (1 - rise / 100)
        for depth in _depths(path.target_depth, stepdown):
            if moves[-1].kind != "G0" or moves[-1].z != safe_z:
                moves.append(Move("G0", z=safe_z))
            moves.append(Move("G0", x=start_x, y=start_y))
            if not segments:
                moves.append(Move("G1", z=-depth, feed=plunge))
                moves.extend(Move("G1", x=x, y=y, feed=feed) for x, y in path.points[1:])
            else:
                current_depth: float | None = None
                for i in range(len(segments) - 1):
                    wanted = min(depth, tab_depth) if segments[i][1] else depth
                    if current_depth is None or abs(wanted - current_depth) > 1e-8:
                        moves.append(Move("G1", z=-wanted, feed=plunge))
                        current_depth = wanted
                    x, y = segments[i + 1][0]
                    moves.append(Move("G1", x=x, y=y, feed=feed))
        moves.append(Move("G0", z=safe_z))
    # Last X is intentionally retained; stock height does not determine parking.
    moves.append(Move("G0", y=max_y))

    all_x = [move.x for move in moves if move.x is not None]
    all_y = [move.y for move in moves if move.y is not None]
    all_z = [move.z for move in moves if move.z is not None]
    bounds = (min(all_x), max(all_x), min(all_y), max(all_y), min(all_z), max(all_z))
    return Program(tuple(paths), tuple(moves), tuple(warnings), bounds, tool)


def _comment(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9 ._/#-]", " ", text).strip()


def grbl_gcode(job: Job, program: Program) -> str:
    tool = program.tool or job.tool
    setup = job.setup
    title = "profile job" if all(path.operation.kind == "profile" for path in program.paths) else "tool job"
    lines = [f"(BabyCAM {title})",
             f"(Tool T{tool.number} {_comment(tool.name)} diameter {number(tool.diameter)} mm)",
             "(XY zero at job origin; Z zero on stock top)",
             "G21 G90 G17 G94", "G54", f"G0 Z{number(setup.safe_z)}"]
    if setup.automatic_spindle:
        lines.append(f"M3 S{tool.rpm}")
        if setup.spindle_delay:
            lines.append(f"G4 P{number(setup.spindle_delay)}")
    else:
        lines.append("(Start spindle manually before cutting)")
    last_feed: float | None = None
    for move in program.moves[1:]:  # Initial safe-Z move was emitted before spindle start.
        axes = [f"{axis}{number(value)}" for axis, value in
                (("X", move.x), ("Y", move.y), ("Z", move.z)) if value is not None]
        if move.kind == "G1" and move.feed != last_feed:
            axes.append(f"F{number(move.feed)}")
            last_feed = move.feed
        lines.append(f"{move.kind} {' '.join(axes)}")
    if setup.automatic_spindle:
        # M5 belongs before the final parking rapid, after the last safe-Z retract.
        parking = lines.pop()
        lines.extend(["M5", parking])
    lines.extend(["M2", ""])
    return "\n".join(lines)
