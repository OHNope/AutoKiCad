#!/usr/bin/env python3
"""Strip all copper (segment/arc/via and copper-pour zones) while preserving Edge.Cuts graphics.

Byte-preserving s-expr surgery over the whole file, so it works on KiCad's multi-line layout and
on single-line boards alike. Only TOP-LEVEL blocks are removed:
  - (segment ...), (arc ...), (via ...)                     -> copper, always removed
  - (zone ...) without a (keepout ...) child                -> copper pour, removed
  - (zone ...) with a (keepout ...) child                   -> rule area, preserved byte-for-byte
Everything else (footprints, pads, nets, Edge.Cuts and other graphics, text, setup) is kept
byte-for-byte. Parens inside quoted strings are ignored so net names like "Net-(U1-CC1)" don't
break depth; a backslash escapes the next character inside a string.
"""
import argparse

COPPER = {"segment", "arc", "via", "zone"}


def top_level_blocks(text):
    """Yield (start, end, token) for every block directly inside the root (kicad_pcb ...)."""
    depth, in_string, escaped, start = 0, False, False, None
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
            if depth == 2:
                start = index
        elif ch == ")":
            if depth == 2 and start is not None:
                token = text[start + 1:index].split(None, 1)[0] if text[start + 1:index].strip() else ""
                yield start, index + 1, token.rstrip(")")
                start = None
            depth -= 1


def is_rule_area(block):
    """True when a zone block has a direct (keepout ...) child: a rule area, not copper."""
    return any(token == "keepout" for _, _, token in top_level_blocks(block))


def strip(text):
    """Return (stripped text, removed counts, kept rule-area count)."""
    removed = {name: 0 for name in sorted(COPPER)}
    kept_rule_areas = 0
    pieces, cursor = [], 0
    for start, end, token in top_level_blocks(text):
        if token not in COPPER:
            continue
        if token == "zone" and is_rule_area(text[start:end]):
            kept_rule_areas += 1
            continue
        removed[token] += 1
        # Drop the block with its own leading indentation and line break.
        cut = start
        while cut > cursor and text[cut - 1] in " \t":
            cut -= 1
        if cut > cursor and text[cut - 1] == "\n":
            cut -= 1
        pieces.append(text[cursor:cut])
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces), removed, kept_rule_areas


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("src", help="complete .kicad_pcb")
    parser.add_argument("dst", help="output .kicad_pcb without copper")
    args = parser.parse_args()
    with open(args.src, encoding="utf-8") as src_file:
        text = src_file.read()
    out, removed, kept_rule_areas = strip(text)
    with open(args.dst, "w", encoding="utf-8") as dst_file:
        dst_file.write(out)
    print(f"wrote {args.dst}: {len(out)} bytes")
    print("removed:", removed)
    print("kept rule areas:", kept_rule_areas)


if __name__ == "__main__":
    main()
