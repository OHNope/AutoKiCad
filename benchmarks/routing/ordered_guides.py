"""Build per-net soft guides for an equal-width group on one octilinear channel."""
import argparse
import json
import math


def ordered_guides(nets, points, layer, width, clearance, gap, available, half_width):
    if len(nets) < 2 or len(set(nets)) != len(nets):
        raise ValueError("specify at least two distinct nets")
    if not all(math.isfinite(x) and x > 0 for x in (width, clearance, gap, available, half_width)):
        raise ValueError("widths and clearances must be finite positive millimetres")
    if gap < clearance:
        raise ValueError("lane gap is below the specified clearance")
    required = len(nets) * width + (len(nets) - 1) * gap + 2 * clearance
    if available < required - 1e-9:
        raise ValueError(f"channel needs {required:.6f} mm between obstacles, has {available:.6f} mm")
    if len(points) < 2:
        raise ValueError("specify an entrance and an exit")

    tangents = []
    normals = []
    for (x, y), (u, v) in zip(points, points[1:]):
        dx, dy = u - x, v - y
        length = math.hypot(dx, dy)
        if not math.isfinite(length) or length == 0 or min(abs(dx), abs(dy), abs(abs(dx) - abs(dy))) > 1e-6:
            raise ValueError("channel segments must be nonzero, horizontal, vertical or 45 degrees")
        tangents.append((dx / length, dy / length))
        normals.append((-dy / length, dx / length))

    # Intersect adjacent offset lines at each bend. Translating the center vertex
    # by just one of its normals would change the pitch on the other segment.
    offsets = [normals[0]]
    for (ax, ay), (bx, by) in zip(normals, normals[1:]):
        dot = ax * bx + ay * by
        if dot < math.sqrt(0.5) - 1e-6:
            raise ValueError("each channel bend must be at most 45 degrees")
        offsets.append(((ax + bx) / (1 + dot), (ay + by) / (1 + dot)))
    offsets.append(normals[-1])

    corridors = []
    for index, net in enumerate(nets):
        distance = (index - (len(nets) - 1) / 2) * (width + gap)
        path = [[round(x + distance * ox, 6), round(y + distance * oy, 6)]
                for (x, y), (ox, oy) in zip(points, offsets)]
        for (x, y), (u, v), (tx, ty) in zip(path, path[1:], tangents):
            if (u - x) * tx + (v - y) * ty <= 0:
                raise ValueError(f"bends consume a complete segment of lane {net}")
        corridors.append({"net": net, "layers": [layer], "polyline_mm": path, "half_width_mm": half_width})
    return {"corridors": corridors}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nets", nargs="+", required=True,
                        help="order across the channel along (-dy, dx), from the entrance towards the exit")
    parser.add_argument("--point", nargs=2, type=float, action="append", required=True, metavar=("X", "Y"),
                        help="repeat for entrance, bends and exit in board mm")
    parser.add_argument("--layer", required=True)
    parser.add_argument("--width-mm", type=float, required=True, help="track width shared by the group")
    parser.add_argument("--clearance-mm", type=float, required=True, help="minimum clearance to foreign copper")
    parser.add_argument("--gap-mm", type=float, help="desired lane edge gap (default: --clearance-mm)")
    parser.add_argument("--available-mm", type=float, required=True, help="measured minimum space between obstacle edges")
    parser.add_argument("--half-width-mm", type=float, required=True, help="half-width of each soft guide")
    args = parser.parse_args()
    try:
        guides = ordered_guides(args.nets, args.point, args.layer, args.width_mm, args.clearance_mm,
                                args.clearance_mm if args.gap_mm is None else args.gap_mm,
                                args.available_mm, args.half_width_mm)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(guides, indent=2))
