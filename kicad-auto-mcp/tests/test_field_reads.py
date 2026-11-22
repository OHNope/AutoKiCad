"""Every field spelling in a consumer must be covered by its freshness contract."""
import ast
from pathlib import Path

from kicad_auto_mcp.sch.field_reads import CONSUMERS, FIELD_CLASSES, RAW_FIELDS, USER_FIELDS, field_id

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "kicad-auto-mcp/src/kicad_auto_mcp"


def test_declared_field_reads_cover_consumer_modules():
    for name, consumer in CONSUMERS.items():
        for module in consumer.modules:
            path = (ROOT if module.startswith("skills/") else PACKAGE) / module
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                    continue
                key = node.value
                if key in ("field:", "property:"):
                    covered = USER_FIELDS in consumer.reads
                elif key in RAW_FIELDS or key in FIELD_CLASSES or key.startswith(("field:", "property:")):
                    covered = consumer.reads_key(key)
                else:
                    continue
                assert covered, f"{name}: {module}:{node.lineno} reads {field_id(key)}"
    for field in CONSUMERS["semantic_handoff"].reads - {USER_FIELDS}:
        assert FIELD_CLASSES[field] == "circuit"
