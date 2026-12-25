"""Where the time goes, from the traces of real requests: what `mitauri speed` prints.

Traces hold durations and names of stages and tools, never words, so the table can be shared as it is.
"""

import json
import statistics
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

LABELS = {
    "first_audio": "First sentence ready to play",
    "stt": "Hearing the words",
    "speaker_id": "Finding who speaks",
    "brain_first_words": "Claude's first words",
    "brain": "Claude's whole answer",
    "tts": "Voice for one sentence",
}


def durations(folder: Path, days: int, today: date | None = None, source: str = "voice") -> tuple[int, dict[str, list[int]]]:
    """How many requests there were, and every duration by stage. Tools are listed by name, as "tool NAME"."""
    oldest = (today or date.today()) - timedelta(days=days - 1)
    requests: set[str] = set()
    found: dict[str, list[int]] = defaultdict(list)
    for path in sorted(folder.glob("*.jsonl")):
        try:
            if date.fromisoformat(path.stem) < oldest:
                continue
        except ValueError:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue  # the server may be in the middle of writing the last line
            if event.get("source") != source:
                continue
            requests.add(event["trace"])
            stage = event["stage"]
            if "ms" not in event or event.get("cached") or event.get("status") == "error":
                continue
            if stage == "tool":
                found[f"tool {event['tool']}"].append(event["ms"])
            elif stage in LABELS:
                found[stage].append(event["ms"])
    return len(requests), found


def report(data_dir: Path, days: int, today: date | None = None) -> str:
    count, found = durations(data_dir / "traces", days, today)
    if not found:
        return f"No spoken requests in the last {days} days."
    names = [stage for stage in LABELS if stage in found]
    names += sorted((n for n in found if n.startswith("tool ")), key=lambda n: -statistics.median(found[n]))
    rows = [f"{count} spoken requests in the last {days} days, in ms after the recording arrived or per step",
            f"{'':34}{'median':>8}{'slowest 10 %':>14}{'count':>7}"]
    for name in names:
        times = sorted(found[name])
        slow = times[min(len(times) - 1, int(len(times) * 0.9))]
        rows.append(f"{LABELS.get(name, name):34}{statistics.median(times):8.0f}{slow:14}{len(times):7}")
    return "\n".join(rows)
