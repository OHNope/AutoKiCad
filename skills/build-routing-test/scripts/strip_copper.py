#!/usr/bin/env python3
"""Strip all copper (segment/arc/via and copper-pour zones) while preserving Edge.Cuts graphics.

Byte-preserving line-based s-expr surgery. Only removes TOP-LEVEL blocks:
  - (segment ...), (arc ...), (via ...)                     -> copper, always removed
  - (zone ...) without a (keepout ...) child                -> copper pour, removed
  - (zone ...) with a (keepout ...) child                   -> rule area, preserved byte-for-byte
  - (gr_line|gr_rect|gr_arc|gr_circle|gr_poly|gr_curve) on "Edge.Cuts"  -> preserved byte-for-byte
Everything else (footprints, pads, nets, silkscreen, text, setup) is kept byte-for-byte.
Parens inside quoted strings are ignored so net names like "Net-(U1-CC1)" don't break depth.
"""
import sys

def scan_line(line, in_string, depth):
    """Advance (in_string, depth) over one line; a backslash escapes the next character in a string."""
    escaped = False
    for ch in line:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
    return in_string, depth

def is_rule_area(block_lines):
    """True when a top-level zone block has a direct (keepout ...) child: a rule area, not copper."""
    text = "\n".join(block_lines)
    depth, in_string, escaped = 0, False, False
    for index, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
            if depth == 2 and text.startswith("(keepout", index) and not text[index + 8].isalnum() \
                    and text[index + 8] != "_":
                return True
        elif ch == ")":
            depth -= 1
    return False

def main():
    src_path, out_path = sys.argv[1], sys.argv[2]
    with open(src_path, encoding="utf-8") as src_file:
        lines = src_file.read().split("\n")

    COPPER = {"segment", "arc", "via", "zone"}
    out = []
    i, n = 0, len(lines)
    depth = 0
    in_string = False

    removed = {"segment": 0, "via": 0, "arc": 0, "zone": 0}
    kept_rule_areas = 0

    while i < n:
        line = lines[i]
        stripped = line.lstrip()
        if depth == 1 and stripped.startswith("(") and not in_string:
            # top-level block begins on this line; classify by first token
            rest = line[line.find("(") + 1:].strip()
            token = rest.split()[0] if rest else ""
            # scan the whole block
            block_lines = []
            d, s_in = depth, in_string
            k = i
            while k < n:
                bl = lines[k]
                block_lines.append(bl)
                s_in, d = scan_line(bl, s_in, d)
                if d == 1:
                    break
                k += 1
            is_copper = token in COPPER
            if token == "zone" and is_rule_area(block_lines):
                is_copper = False
                kept_rule_areas += 1
            if is_copper:
                removed[token] = removed.get(token, 0) + 1
            else:
                out.extend(block_lines)
            depth, in_string = d, s_in
            i = k + 1
        else:
            in_string, depth = scan_line(line, in_string, depth)
            out.append(line)
            i += 1

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))

    print(f"wrote {out_path}: {len(out)} lines")
    print("removed:", removed)
    print("kept rule areas:", kept_rule_areas)

if __name__ == "__main__":
    main()
