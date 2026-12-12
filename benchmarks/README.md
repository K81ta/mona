# Reproducing the mona benchmarks

Run the suite from a source checkout with Python 3.11 or later, mona's runtime dependencies, Git and tar. It brings up a temporary localhost HTTP server, generates deterministic data and deletes the temporary trial directories. Use an empty work parent with at least 1 GiB free on the filesystem under test. Use an absolute output path separate from the temporary trial directories.

```sh
python benchmarks/run.py --work-root /tmp --output /tmp/mona-measurements \
  --repetitions 3 --scaling-controls
python benchmarks/report.py /tmp/mona-measurements > /tmp/mona-summary.md
```

For a subset, pass `--cases BM-01 BM-06`. The default run includes the v0.7.0 baseline where endpoints are equivalent. The runner extracts both source revisions with `git archive`. Pass `--revision COMMIT` to fix the current source revision explicitly. The recorded results identify the commit used. For only the archived current implementation, add `--no-baseline`. Use `--installed` to select mona installed in the current Python environment, or `--source-tree ./src` to select an explicit source directory. Those two modes run the selected implementation directly without Git. The fixture generator can also run independently:

```sh
python benchmarks/fixtures.py /tmp/mona-fixture --files 24 --bytes 4194304
```

This writes deterministic incompressible binary data from SHAKE-256 with the declared seed. The byte profile models groups of multi-megabyte files. The inputs represent byte volume. Real FASTQ encoding, application access and network performance require separate experiments. The default acquisition dataset has 24 files, each 4 MiB (96 MiB total). The server also has 12 extra files for the overlap experiment and two synthetic reference revisions. The staged scenario has 256 files at 64 KiB each (16 MiB total).

| Experiment | Timed work and expected endpoint |
| --- | --- |
| BM-01 | Initialize, declare 24 known SHA-256 pins and acquire 96 MiB into an empty workspace. |
| BM-02 | Repeat the same task in another workspace with a previously populated cache. No body downloads are required if all pins can be reused. |
| BM-03 | Acquire a distinct cohort of 24 files, including 12 known pins from the preceding project. With the reusable objects available, 48 MiB is new. |
| BM-04 | Estimate what is missing and sync a new workspace with 18 inputs in an administrator-prepared read-only pool and six missing inputs. Independently compare pool index/data and verify all placements. |
| BM-05 | Adopt the same 24 files already present. Verify their SHA-256 and that the operation leaves each input inode and mtime unchanged. |
| BM-06 | Restore the same 24 files in a fresh workspace from shared metadata with a cold cache. The v0.7.0 comparison receives `mona.toml` and `mona.lock`, which together convey the same pins and URL information. |
| BM-07 | Compute a plan for 100, 1,000 and 10,000 fixed inputs with a tenth as many Selections and as many cache entries as inputs. Half the cache entries match inputs. The setup writes deterministic cache objects and matching verified index records before timing, and the measured plan uses the production cache reader. Extra controls vary Selection and cache counts independently at the largest input count. |
| BM-08 | Retain six scoped captures of 15 files each, with differing memberships and overlapping pinned payloads. Retain each capture's exact copy layout and named listing. |
| BM-09 | Apply two added inputs, one removal and a new version of a typed reference, using an empty destination for the revised layout. Verify the earlier reference bytes and the complete new layout. |
| BM-10 | Use the same Snapshot with a cold private cache and with an independently populated private cache at a different location. Restore to different roots and verify that both IDs and all payloads remain identical. |
| BM-11 | Resolve and fetch a 32-file pilot from 256 declared files, move only Intent and Pending to a fresh root and resume the original adopted set. Refetching the pilot in this cold environment is expected. Verify the final Snapshot, complete payloads and removal of Pending. |
| BM-12 | Compute Dataset ID and Snapshot ID for 100, 1,000 and 10,000 inputs, with a Pair Binding for every two inputs. Separately time Snapshot ID after Dataset ID is memoized. At the largest input count also measure a dataset with no Bindings. |

For BM-01 through BM-03, both releases receive the same explicit SHA-256 pins. A bare mutable URL with no trusted checksum has different transfer semantics. This setup allows mona to reuse a verified object without assuming that the mutable remote bytes still match a previously acquired file. All measured transfer stages use at most four concurrent transfers and explicit copy placement where available. BM-05 compares in-place pinning, and BM-06 compares restored bytes and required metadata, independent of the shape of each metadata format. The remaining benchmark endpoints include capabilities absent from the earlier workflow or scale dimensions with different semantics.

The HTTP fixture uses real body and metadata connections. Client routing is scoped to the reserved benchmark hostname and listener port. Production transport and verification run after that routing shim. The separate public test exercises the production HTTPS path. Run it with the pinned [public experiment definition](public-experiments.json).

```sh
python benchmarks/run_public.py --installed --output /tmp/mona-public.json
```

See [external comparisons](external-comparison.md) for the shell recipe, nf-core/fetchngs, DVC, DataLad, git-annex and workflow-managed acquisition. Machine-readable [agent tasks](agent-tasks.json) define separate future experiments. The suite and regular tests run without an AI API.

## Metrics

- **Wall and CPU time** include CLI dispatch and production service work for all measured operations in a stage. Python worker preparation and result serialization are outside the measured interval. BM-12 times the specified ID computation on the normalized in-memory fixture. Peaks use the worker executable’s own high-water RSS from Linux’s `VmHWM` and `getrusage` on macOS. BM-12 also records the high-water mark immediately before the calculation. The shell condition reports the maximum of the invoking worker and any waited-for child, plus total child CPU.
- **Network bytes** are bytes of HTTP bodies written by the origin. Metadata counts are actual HEAD requests and payload acquisition counts are actual GET requests. The body byte counter uses response content only. Transfers occur on the same host with generated fixture files and no forced kernel cache drop. “Cold” and “warm” describe product-level reuse.
- **I/O** is the Linux process `/proc/self/io` delta. `rchar` and `wchar` include actual read/write syscall bytes, regardless of page-cache hits. The `read_bytes` and `write_bytes` counters represent kernel-attributed backing storage I/O. OS caching and asynchronous writes affect attribution. These are distinct from HTTP counters and from bytes retained on disk.
- **Storage** uses the change in summed `st_blocks × 512` for trial-root directories and distinct inodes (including metadata and tool storage). The apparent file size column uses `st_size`. The allocation metric covers blocks reported for each inode. The forced copy trials avoid copy-on-write sharing between distinct inodes. The metadata column covers generated JSON, TOML, TSV, SQLite and lock files, excluding empty locks and the original fixture source. Fixture files and pool/cache conditioning are excluded from additional allocation when already present at stage start.
- **Hash input bytes** count bytes passed to mona's hashlib calls, by algorithm. This includes hashed metadata and repeated hashing of the same bytes. The benchmark wraps mona's hashlib calls, so measured timings include that instrumentation overhead. The shell fixture hashes each successfully placed input exactly once and reports the sum of those input sizes. Independent postcondition hashing is excluded from both.
- **Reuse and restoration** are measured against the independently known manifest. The per-stage reuse fraction is the number of required files placed without a body GET divided by the number needed for that acquisition. All fixtures within the acquisition trials use distinct Content, and BM-04 measures pool reuse separately from cache reuse. Existing-file adoption has no acquisition reuse denominator. A restore succeeds only when every expected path is present and every byte digest matches. The same-size mutation trial uses each release's own verify command and requires a failure. Result summaries record the number of verified successes and trials.
- **Operations and code** count user-visible CLI invocations within the stage. The operation count for the standalone identity function is null. Count project-specific data declarations in the metadata metric. Generic benchmark or shell code is reported separately from project scripts.
- **Unknown and unavailable metrics** appear as JSON null or absent fields and blank CSV cells. Zero represents an observed zero. The runner emits results after all selected trials finish and stops when an assertion fails.

The suite emits [JSON and CSV measurements](results/), environment metadata, and independent identity checks. Recorded commands and nested summaries use fixture-relative aliases such as `$CASE` in place of local checkout or trial paths. The [summary generator](report.py) aggregates medians and min–max ranges without reducing repeated trials to a single best run. The result files describe the recorded source revision and Linux test environment.

## Identity checks

The portable Dataset ID is computed from a typed forest. Every leaf contributes its Content identity and effective role. Every Binding contributes its kind, semantic sample key if present, child roles and child hashes. An ordered Binding retains its child order. Order-independent children and forest roots are sorted. Logical occurrences are retained even when digest values are equal. The Dataset ID therefore captures input multiplicity and analysis relationships independently of per-project IDs, placement, source URLs and Selections.

The Snapshot ID additionally commits to the complete versioned definition, including inputs, paths, sources, Selections and lineage. The benchmark changes one component at a time and checks both IDs. It also tests two researchers constructing the same pairing from a local directory and from a mirror, and restores a historical Snapshot after acquiring a successor and removing the originating workspace. Identity tests are independent of the measured BM-12 scaling cases.
