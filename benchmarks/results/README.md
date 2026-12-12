# Recorded experiments

[Summary](summary.md), [raw JSON](measurements.json), [CSV](measurements.csv), [environment](environment.json) and [identity checks](identity.json)

The recorded synthetic comparison used the local Wave 5 development revision at `709c6e1` and the original `v0.7.0` tag at `c69097d`. Both revisions were extracted with `git archive`. Each recorded condition has three trials on one Linux x86-64 host with ext4. It uses generated data and a localhost origin. The Linux page cache and background system workload remained under ordinary OS management. All reported wall times include the overhead of the measurement wrappers and are scoped to the documented operations. The independent validity checks ran outside timed operations.

To repeat the benchmark protocol with the checked-out commit, use `HEAD`. Make the public `v0.7.0` tag available locally for the baseline comparison. Write the new measurements outside this directory.

```sh
python benchmarks/run.py --revision HEAD --work-root /path/to/ext4 \
  --output /tmp/mona-measurements --repetitions 3 --scaling-controls
python benchmarks/run.py --revision HEAD --work-root /path/to/ext4 \
  --output /tmp/mona-measurements/shell --repetitions 3 --cases BM-01 BM-02 BM-03 --shell-only
python benchmarks/report.py /tmp/mona-measurements /tmp/mona-measurements/shell \
  > /tmp/mona-measurements/summary.md
```

The recorded shell comparison used the local Wave 4 development revision at `9de3be9`. It runs the unchanged shell script with the same file generator, byte counts and endpoints. It uses the prior study as an explicit copy source. [Shell environment](shell/environment.json)

## Observed data movement and integrity

The cold acquisition of 24 files transferred 100,663,296 body bytes in each tool. Across three warm acquisitions, the current mona reused all 24 known objects with zero body bytes. For 12 overlapping inputs, it transferred 50,331,648 body bytes for the other 12. The v0.7.0 CLI fetched 100,663,296 body bytes in each of these scenarios. The curl script reused the same bytes from the explicitly supplied prior workspace. The current mona acquired and verified the same manifests, used more local processing time, and retained its own cache. The measured localhost timings describe these specific operations and layouts.

Against the preceding Wave 4 measurements at `9de3be9`, the Wave 5 acquisition and shared-pool sync stages used 24 HEAD requests per 24-input project, compared with 48 in Wave 4. Cold acquisition hashed 304,040,551 bytes, compared with 404,573,109 in Wave 4. The staged pilot used 288 HEAD requests and its resume used 224, half the prior counts. Verified payload sizes and GET counts matched the Wave 4 measurements in every condition. The 24-input cold, warm and overlap stages had median wall times of 2.019, 1.377 and 1.759 seconds on this host. The corresponding Wave 4 times were 1.902, 1.206 and 1.552 seconds. These results quantify the change in transfer and hash work separately from the measured elapsed times.

The read-only pool trial transferred only six files and 25,165,824 body bytes, and all files in the pool matched their initial content and timestamps afterward. Six analysis captures verified 90 relative file placements and sent no body requests. Three new or revised files in the dataset-update trial required 12,582,912 body bytes. The staged pilot fetched 32 files and 2,097,152 body bytes. With only Intent and Pending carried forward, the fresh environment fetched and verified all 256 files and 16,777,216 body bytes, including the pilot files.

The new and v0.7.0 workflows both restored all 24 expected files in all three independent cold trials. The new workflow shared one Snapshot and v0.7.0 shared its two metadata files. The same-size mutation was diagnosed in all 18 integrity trials. Independent identity checks verified route and layout invariance, input occurrence and Binding sensitivity, Selection independence, independently constructed equivalent datasets, and restoration of the archived revision.

The live UCSC experiment used a development wheel with version `1.0.0`, built and installed from a Git-free export. The record identifies the source commit, the wheel and its SHA-256, the received sizes reported independently by `verify-public` and `restore`, and the digest of the restored file. [Public experiment record](public.json)

DVC, DataLad, git-annex, Nextflow and Snakemake executables were unavailable on the measurement host. [External comparison procedures](../external-comparison.md) specify paired populations and endpoints for future experiments. ENA supplied the sequencing file name, MD5 and byte count for the nf-core/fetchngs comparison definition. Its payload SHA-256 and nf-core/fetchngs performance remain unmeasured. [ENA file report](https://www.ebi.ac.uk/ena/portal/api/filereport?accession=SRR11605097&result=read_run&fields=run_accession,experiment_accession,fastq_bytes,fastq_md5,fastq_ftp&format=tsv)

The isolated workspace and cache tests used different local directories on one host. Hardware-to-hardware, network filesystem, WAN latency, macOS and AI agent outcomes remain unmeasured.
