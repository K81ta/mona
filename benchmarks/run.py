"""Run reproducible benchmark scenarios and emit raw JSON and CSV."""

from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

import scenarios as cases
from fixtures import make_files, portable_trace
from origin import serve

HERE = Path(__file__).resolve().parent
NETWORK_FIELDS = ("network_payload_bytes", "metadata_requests", "body_requests")
CASE_NAMES = tuple(f"BM-{number:02d}" for number in range(1, 13))
BASELINE_CASES = frozenset(("BM-01", "BM-02", "BM-03", "BM-05", "BM-06"))
BASELINE = "v0.7.0"
METADATA_SUFFIXES = (".json", ".jsonl", ".tsv", ".toml", ".sqlite3", ".mona.json")
METADATA_FILENAMES = {"mona.lock"}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


def environment(repo, work, baseline, revision, source_mode, product_module_path):
    os_release = platform.freedesktop_os_release() if sys.platform.startswith("linux") else {}
    filesystem = None
    if shutil.which("findmnt"):
        filesystem = subprocess.check_output(
            ["findmnt", "--noheadings", "--output", "FSTYPE", "--target", work], text=True
        ).strip().splitlines()[-1]
    return {
        "recorded_at_utc": datetime.now(UTC).isoformat(),
        "revision": revision,
        "source_mode": source_mode,
        "product_module_path": "mona/__init__.py" if product_module_path is not None else None,
        "installed_version": version("mona-biodata") if source_mode == "installed interpreter" else None,
        "baseline_revision": git(repo, "rev-parse", BASELINE) if baseline else None,
        "os": platform.system(),
        "os_release": os_release.get("PRETTY_NAME"),
        "kernel": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "cpu_affinity_count": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
        "filesystem": filesystem,
        "filesystem_fragment_bytes": os.statvfs(work).f_frsize,
        "httpx": version("httpx"),
        "tomlkit": version("tomlkit"),
        "git": subprocess.check_output(["git", "--version"], text=True).strip() if revision else None,
        "curl": subprocess.run(["curl", "--version"], capture_output=True, text=True, check=True).stdout.splitlines()[0]
        if shutil.which("curl") else None,
    }


def allocated(directory):
    """Deduplicate hard-linked blocks and keep allocation distinct from apparent size."""
    seen = set()
    blocks = 0
    apparent = 0
    metadata = 0
    for path in (directory, *directory.rglob("*")):
        info = path.lstat()
        key = (info.st_dev, info.st_ino)
        if hasattr(info, "st_blocks") and key not in seen:
            blocks += info.st_blocks * 512
            seen.add(key)
        if stat.S_ISREG(info.st_mode):
            apparent += info.st_size
            if path.name.endswith(METADATA_SUFFIXES) or path.name in METADATA_FILENAMES:
                metadata += info.st_size
    return {"allocated_bytes": blocks if seen else None, "apparent_file_bytes": apparent,
            "metadata_file_bytes": metadata}


class Run:
    def __init__(
        self, root, origin, source, baseline, case, repeat, data_count, data, product_module_path=None,
    ):
        self.root = root
        self.runner_dir = HERE
        root.mkdir()
        self.data = data
        self.data_count = data_count
        self.origin = origin
        self.source = source
        self.product_module_path = product_module_path
        self.baseline = baseline
        self.case = case
        self.repeat = repeat
        self.results = []

    def state(self, state):
        return self.root / "states" / state

    def invoke(self, tool, commands=None, *, state="default", **params):
        state_dir = self.state(state)
        transient = state_dir / "tmp"
        transient.mkdir(parents=True, exist_ok=True)
        source = self.baseline if tool == cases.OLD else self.source
        env = {key: value for key, value in os.environ.items()
               if key.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}}
        env.update({
            "XDG_CACHE_HOME": str(state_dir / "cache"),
            "XDG_CONFIG_HOME": str(state_dir / "config"),
            "XDG_STATE_HOME": str(state_dir / "state"),
            "TMPDIR": str(transient),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        python_flags = []
        if source is None:
            env.pop("PYTHONPATH", None)
            python_flags.extend(("-E", "-s", "-B"))
        else:
            env["PYTHONPATH"] = str(source)
        verify_origin = tool == cases.NEW and self.product_module_path is not None
        plan = {
            "tool": tool, "commands": commands, "port": self.origin.port, "verify_origin": verify_origin, **params,
        }
        process = subprocess.run(
            [sys.executable, *python_flags, str(HERE / "worker.py")], input=json.dumps(plan),
            text=True, capture_output=True, cwd=self.root, env=env, check=False,
        )
        if process.returncode:
            raise RuntimeError(f"{self.case} {tool} {commands}\n{process.stdout}\n{process.stderr}")
        result = json.loads(process.stdout)
        if verify_origin and result.pop("product_module_path") != self.product_module_path:
            raise RuntimeError("Benchmark worker imported a different mona distribution")
        return result

    def setup(self, tool, commands, *, state="default"):
        return self.invoke(tool, commands, state=state)

    def measure(self, stage, tool, commands=None, *, state="default", **metadata):
        before_tree = allocated(self.root)
        before_network = self.origin.counters()
        params = {key: metadata[key] for key in ("identity", "inputs", "bindings") if key in metadata}
        result = self.invoke(tool, commands, state=state, **params)
        result = portable_trace(result, (
            (str(self.root), "$CASE"),
            (self.origin.url, "$ORIGIN"),
            (str(HERE), "$BENCHMARKS"),
        ))
        after_network = self.origin.counters()
        after_tree = allocated(self.root)
        row = {
            "benchmark": self.case,
            "stage": stage,
            "tool": tool,
            "repetition": self.repeat,
            "environment": state,
            "project_specific_code_lines": 0,
            "operation_count": len(commands) if commands is not None else None,
            **metadata,
            **result,
            **{key: after_network[key] - before_network[key] for key in NETWORK_FIELDS},
            **{key: value for key, value in after_tree.items()},
            **{f"additional_{key}": value - before_tree[key] if value is not None else None
               for key, value in after_tree.items()},
        }
        self.results.append(row)
        print(f"{self.case} {tool} #{self.repeat} {stage} {result['wall_seconds']:.4f}s", file=sys.stderr)
        return row


def write_results(output, metadata, rows, identity):
    output.mkdir(parents=True, exist_ok=True)
    (output / "environment.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    (output / "measurements.json").write_text(
        json.dumps({"schema": "mona.benchmark/1", "measurements": rows}, indent=2) + "\n", encoding="utf-8"
    )
    (output / "identity.json").write_text(json.dumps(identity, indent=2) + "\n", encoding="utf-8")
    columns = sorted({key for row in rows for key in row if key not in {"commands", "process_io", "hash_bytes_by_algorithm"}})
    io_keys = sorted({key for row in rows for key in row["process_io"]})
    with (output / "measurements.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=[*columns, "hash_input_bytes", *io_keys], lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({
                **{column: row.get(column) for column in columns},
                "hash_input_bytes": sum(row["hash_bytes_by_algorithm"].values())
                if row["hash_bytes_by_algorithm"] is not None else None,
                **row["process_io"],
            })


def workloads(args, work, baseline, source, product_module_path):
    data = work / "origin"
    files = make_files(data, args.files + args.files // 2, args.file_bytes)
    prior = files[:args.files]
    references = make_files(data, 2, args.file_bytes, prefix="reference")
    staged = make_files(data, args.staged_files, args.staged_file_bytes, prefix="staged")
    rows = []
    identity = []
    with serve(data) as origin:
        for repeat in range(1, args.repetitions + 1):
            for case in args.cases:
                variants = [cases.SHELL] if args.shell_only else [cases.NEW]
                if baseline and case in BASELINE_CASES:
                    variants.append(cases.OLD)
                # Alternate order to avoid version always following another version's warm page cache.
                if repeat % 2 == 0:
                    variants.reverse()
                for tool in variants:
                    run = Run(work / f"{case}-{repeat}-{tool}", origin, source, baseline,
                              case, repeat, args.files, data, product_module_path)
                    if tool == cases.SHELL:
                        cases.shell_acquisition(run, case, files)
                    elif case in {"BM-01", "BM-02", "BM-03"}:
                        cases.acquisitions(run, tool, case, prior if case == "BM-01" else files)
                    elif case == "BM-04":
                        cases.hpc(run, prior)
                    elif case == "BM-05":
                        cases.adoption(run, tool, prior)
                    elif case in {"BM-06", "BM-10"}:
                        cases.independent(run, tool, prior, portability=case == "BM-10")
                    elif case == "BM-07":
                        for scale in args.scales:
                            point = Run(run.root / str(scale), origin, source, baseline,
                                        case, repeat, args.files, data, product_module_path)
                            cases.plan_scaling(point, scale, max(1, scale // 10), scale)
                            run.results.extend(point.results)
                        if args.scaling_controls:
                            scale = args.scales[-1]
                            for label, selections, cache_entries in (
                                ("no-selections", 0, scale),
                                ("no-cache-entries", max(1, scale // 10), 0),
                            ):
                                point = Run(run.root / label, origin, source, baseline,
                                            case, repeat, args.files, data, product_module_path)
                                cases.plan_scaling(point, scale, selections, cache_entries)
                                run.results.extend(point.results)
                    elif case == "BM-08":
                        cases.analysis_snapshots(run, prior)
                    elif case == "BM-09":
                        cases.updates(run, prior, references)
                    elif case == "BM-11":
                        cases.partial(run, staged)
                    elif case == "BM-12":
                        for scale in args.scales:
                            for algorithm in ("dataset", "snapshot", "snapshot_after_dataset"):
                                run.measure(f"identity_{algorithm}", tool, identity=algorithm,
                                            inputs=scale, bindings=scale // 2)
                        if args.scaling_controls:
                            for algorithm in ("dataset", "snapshot", "snapshot_after_dataset"):
                                run.measure(f"identity_{algorithm}", tool, identity=algorithm,
                                            inputs=args.scales[-1], bindings=0)
                    rows.extend(run.results)
                    shutil.rmtree(run.root)
            if "BM-06" in args.cases:
                run = Run(work / f"identity-{repeat}", origin, source, baseline, "identity",
                          repeat, args.files, data, product_module_path)
                identity.append({"repetition": repeat, "checks": cases.identity_checks(run, prior)})
                rows.extend(run.results)
                shutil.rmtree(run.root)
    return rows, identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=HERE.parent)
    source_args = parser.add_mutually_exclusive_group()
    source_args.add_argument("--revision", help="Git commit to measure as the current implementation (default: HEAD)")
    source_args.add_argument("--installed", action="store_true", help="Use mona installed in the current interpreter")
    source_args.add_argument("--source-tree", type=Path, help="Use the explicitly given src directory without Git")
    parser.add_argument("--work-root", type=Path, required=True, help="Existing parent for removable test fixtures")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--files", type=int, default=24)
    parser.add_argument("--file-bytes", type=int, default=4 * 1024 * 1024)
    parser.add_argument("--staged-files", type=int, default=256)
    parser.add_argument("--staged-file-bytes", type=int, default=64 * 1024)
    parser.add_argument("--scales", type=int, nargs="+", default=(100, 1000, 10000))
    parser.add_argument("--scaling-controls", action="store_true")
    parser.add_argument("--cases", choices=CASE_NAMES, nargs="+", default=CASE_NAMES)
    parser.add_argument("--no-baseline", action="store_true")
    parser.add_argument("--shell-only", action="store_true", help="Run the pinned curl script on BM-01 through BM-03")
    args = parser.parse_args()
    args.repo = args.repo.resolve()
    if min(args.scales) < 2 or args.files < 20 or args.files % 2 or min(
        args.repetitions, args.file_bytes, args.staged_files, args.staged_file_bytes
    ) < 1:
        parser.error("Use an even data count of at least 20 and positive fixture sizes")
    if args.shell_only and not set(args.cases) <= {"BM-01", "BM-02", "BM-03"}:
        parser.error("--shell-only requires --cases BM-01 BM-02 BM-03 or a subset")
    if args.installed and not (sys.flags.ignore_environment and sys.flags.no_user_site):
        # Match worker imports and ignore ambient Python paths in this mode.
        os.execv(sys.executable, [sys.executable, "-E", "-s", "-B", __file__, *sys.argv[1:]])
    source_mode = "git archive"
    baseline = revision = None
    with tempfile.TemporaryDirectory(prefix="mona-benchmark-", dir=args.work_root) as directory:
        work = Path(directory).resolve()
        if args.installed:
            source_mode = "installed interpreter"
            source = None
        elif args.source_tree:
            source_mode = "source tree"
            source = args.source_tree.resolve()
            if not (source / "mona" / "__init__.py").is_file():
                parser.error("--source-tree must contain the mona package (e.g. ./src)")
        else:
            revision = git(args.repo, "rev-parse", "--verify", "--end-of-options", (args.revision or "HEAD") + "^{commit}")

            def extract(commit, destination):
                destination.mkdir()
                archive = subprocess.check_output(["git", "-C", args.repo, "archive", commit, "src"])
                subprocess.run(["tar", "-xf", "-", "-C", destination], input=archive, check=True)
                return destination / "src"

            source = extract(revision, work / "current")
            if not args.no_baseline and not args.shell_only:
                baseline = extract(BASELINE, work / "v0.7.0")
        if source is not None:
            sys.path.insert(0, str(source))
        product_module_path = None
        if source_mode != "git archive":
            spec = find_spec("mona")
            if spec is None or not spec.origin:
                parser.error("The selected interpreter or source directory does not provide mona")
            product_module_path = str(Path(spec.origin).resolve())
        metadata = environment(args.repo, work, baseline, revision, source_mode, product_module_path)
        metadata["profile"] = {
            key: getattr(args, key) for key in (
                "repetitions", "files", "file_bytes", "staged_files", "staged_file_bytes", "scales", "cases",
                "scaling_controls", "shell_only",
            )
        }
        rows, identity = workloads(args, work, baseline, source, product_module_path)
        write_results(args.output, metadata, rows, identity)


if __name__ == "__main__":
    main()
