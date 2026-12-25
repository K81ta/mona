"""Summarize all measured trials by workload, tool and scale."""

import argparse
import json
from collections import defaultdict
from pathlib import Path
from statistics import median


def group_key(row):
    return (
        row["benchmark"], row["stage"], row["tool"], row.get("inputs", -1),
        row.get("selections", -1), row.get("cache_entries", -1), row.get("bindings", -1),
    )


def fmt_time(rows, key):
    values = [row[key] for row in rows]
    return f"{median(values):.4f} ({min(values):.4f}–{max(values):.4f})"


def fmt_number(rows, key):
    values = [row[key] for row in rows if row.get(key) is not None]
    return f"{median(values):,.0f}" if values else "—"


def count_condition(rows, key):
    tested = [row[key] for row in rows if key in row]
    return f"{sum(tested)}/{len(tested)}" if tested else "—"


def parameter(value):
    return f"{value:,}" if value >= 0 else "—"


def summarize(directory):
    groups = defaultdict(list)
    run = json.loads((directory / "measurements.json").read_text())
    environment = json.loads((directory / "environment.json").read_text())
    for row in run["measurements"]:
        groups[group_key(row)].append(row)
    revision = environment["revision"]
    source = f"Source revision `{revision[:12]}`" if revision else environment["source_mode"].capitalize()
    lines = [
        "## Measured benchmark summary",
        "",
        (f"{source} on {environment['os']} {environment['machine']} with "
        f"Python {environment['python']}, filesystem {environment['filesystem']}."),
        "",
        ("Wall and CPU are median (min–max) seconds. Other numeric columns show medians. "
        "A dash denotes an inapplicable metric. Each row groups only identical workload parameters."),
        "",
        ("| Experiment | Stage | Tool | Inputs | Selections | Cache entries | Bindings | Trials | "
        "Wall (s) | CPU (s) | Body bytes | HEAD | GET | Added allocation (B) | "
        "Added metadata (B) | Peak RSS (B) | Restored | Mismatch detected |"),
        ("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | "
        "---: | ---: | ---: | ---: | ---: |"),
    ]
    for key, rows in sorted(groups.items()):
        experiment, stage, tool, inputs, selections, cache, bindings = key
        lines.append(
            "| " + " | ".join([
                experiment, stage.replace("_", " "), tool, *map(parameter, (inputs, selections, cache, bindings)),
                str(len(rows)), fmt_time(rows, "wall_seconds"),
                fmt_time(rows, "cpu_seconds"), fmt_number(rows, "network_payload_bytes"),
                fmt_number(rows, "metadata_requests"), fmt_number(rows, "body_requests"),
                fmt_number(rows, "additional_allocated_bytes"), fmt_number(rows, "additional_metadata_file_bytes"),
                fmt_number(rows, "peak_rss_bytes"), count_condition(rows, "restored_verified"),
                count_condition(rows, "content_mismatch_detected"),
            ]) + " |"
        )
    lines.extend([
        "", ("See the raw JSON and CSV for per-trial process I/O, hash input bytes, reuse fractions, "
        "operation counts, project-specific code and serialized Snapshot sizes."), "",
    ])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", nargs="+", type=Path)
    args = parser.parse_args()
    print("# Benchmark results\n")
    print("\n\n".join(summarize(result).rstrip() for result in args.results))


if __name__ == "__main__":
    main()
