"""Every event kind the backend records has a plain-language line in the UI timeline.

An event kind missing from `web/src/lib/timeline.ts` falls through to its raw
JSON payload, which is what happened to three kinds added after the timeline.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "agentchaos"
TIMELINE = ROOT / "web" / "src" / "lib" / "timeline.ts"

# emit("lane", "kind", ...) on one line or split over lines, and named constants.
EMIT = re.compile(r'\.emit\(\s*"(?:agent|proxy|ground_truth)",\s*"([a-z_]+)"', re.S)
CONSTANT = re.compile(r'^[A-Z_]+ = "([a-z_]+)"$', re.M)
LANE_CONSTANT = re.compile(r'\.emit\(\s*"(?:agent|proxy|ground_truth)",\s*([A-Z_]+)\b')


def emitted_kinds() -> set[str]:
    kinds: set[str] = set()
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        kinds.update(EMIT.findall(text))
        constants = dict((m.group(0).split(" = ")[0], m.group(1)) for m in CONSTANT.finditer(text))
        kinds.update(constants[name] for name in LANE_CONSTANT.findall(text) if name in constants)
    return kinds


def test_scan_finds_the_core_kinds() -> None:
    kinds = emitted_kinds()
    assert {"tool_call", "fault_injected", "state_change", "invariants_checked"} <= kinds
    assert "agent_crashed" in kinds  # emitted through a named constant


def test_every_emitted_kind_is_described_in_the_timeline() -> None:
    described = set(re.findall(r'case "([a-z_]+)":', TIMELINE.read_text()))
    missing = sorted(emitted_kinds() - described)
    assert missing == [], f"timeline.ts shows raw JSON for: {missing}"
