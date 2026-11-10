import importlib.util
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "scripts" / "strip_copper.py"
spec = importlib.util.spec_from_file_location("strip_copper", SCRIPT)
strip_copper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(strip_copper)


class StripCopperTest(unittest.TestCase):
    def test_escaped_quote_does_not_end_a_string(self):
        # An odd number of escaped quotes used to flip the string state and break block depth.
        text = '(kicad_pcb (gr_text "2.54\\" (x)" (at 1 2)) (via (at 1 1)))'
        out, removed, _ = strip_copper.strip(text)
        self.assertEqual(removed["via"], 1)
        self.assertIn('(gr_text "2.54\\" (x)" (at 1 2))', out)

    def test_single_line_board_is_stripped(self):
        # The kicad-auto writer emits the whole board on one line (rec11): nothing used to match.
        text = ('(kicad_pcb (version 20261031) (net 1 "GND") (footprint "R" (pad "1" smd (net 1 "GND")))'
                ' (segment (start 1 1) (end 2 2) (layer "F.Cu") (net 1)) (via (at 2 2) (net 1))'
                ' (zone (net 1) (layer "B.Cu")) (zone (layer "F.Cu") (keepout (tracks not_allowed)))'
                ' (gr_line (start 0 0) (end 9 0) (layer "Edge.Cuts")))\n')
        out, removed, kept = strip_copper.strip(text)
        self.assertEqual((removed["segment"], removed["via"], removed["zone"], kept), (1, 1, 1, 1))
        self.assertEqual(out, '(kicad_pcb (version 20261031) (net 1 "GND") (footprint "R" (pad "1" smd'
                              ' (net 1 "GND"))) (zone (layer "F.Cu") (keepout (tracks not_allowed)))'
                              ' (gr_line (start 0 0) (end 9 0) (layer "Edge.Cuts")))\n')

    def test_keeps_edge_cuts_and_removes_copper(self):
        source = """(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (segment (start 1 1) (end 2 2) (width 0.2) (layer "F.Cu") (net 1))
  (arc (start 2 2) (mid 3 3) (end 4 2) (stroke (width 0.2) (type default)) (layer "B.Cu") (net 1))
  (via (at 2 2) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
  (zone (net 1) (net_name "GND") (layer "B.Cu") (hatch edge 0.5))
  (gr_rect (start 0 0) (end 10 10) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
  (gr_text "keep me" (at 1 1) (layer "F.SilkS"))
)\n"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.kicad_pcb"
            dst = Path(tmp) / "dst.kicad_pcb"
            src.write_text(source, encoding="utf-8")
            import sys
            old_argv = sys.argv
            try:
                sys.argv = [str(SCRIPT), str(src), str(dst)]
                strip_copper.main()
            finally:
                sys.argv = old_argv
            output = dst.read_text(encoding="utf-8")

        self.assertNotIn("(segment ", output)
        self.assertNotIn("(arc ", output)
        self.assertNotIn("(via ", output)
        self.assertNotIn("(zone ", output)
        self.assertIn('(gr_rect (start 0 0) (end 10 10)', output)
        self.assertIn('(layer "Edge.Cuts")', output)
        self.assertIn('(gr_text "keep me"', output)

    def test_keeps_rule_area_zones(self):
        source = """(kicad_pcb (version 20240108) (generator pcbnew)
  (zone (net 1) (net_name "GND") (layer "B.Cu") (hatch edge 0.5))
  (zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (name "antenna")
    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed)
      (footprints allowed))
    (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))
)\n"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.kicad_pcb"
            dst = Path(tmp) / "dst.kicad_pcb"
            src.write_text(source, encoding="utf-8")
            import sys
            old_argv = sys.argv
            try:
                sys.argv = [str(SCRIPT), str(src), str(dst)]
                strip_copper.main()
            finally:
                sys.argv = old_argv
            output = dst.read_text(encoding="utf-8")

        self.assertNotIn('(net_name "GND")', output)
        self.assertIn('(name "antenna")', output)
        self.assertIn("(keepout (tracks not_allowed)", output)


if __name__ == "__main__":
    unittest.main()
