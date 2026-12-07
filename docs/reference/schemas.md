# Project file schemas

`mona` persists all project state in two versioned files at the project root: `mona.toml` (declared input recipes) and `mona.lock` (measured byte sizes and SHA-256 digests). `mona` v0.6.0 strictly requires **format 5** for both files and rejects format 4 and earlier with exit `2`.

## Complete format-5 example

=== "Manifest"

    ```toml title="mona.toml"
    version = 5

    [[input]]
    out = "refs/mt.fa.gz"

    [input.source]
    kind = "reference"
    provider = "ensembl"
    release = "116"
    species = "homo_sapiens"
    assembly = "GRCh38"
    member = "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
    ```

=== "Lockfile"

    ```json title="mona.lock"
    {
      "lock_version": 5,
      "files": {
        "refs/mt.fa.gz": {
          "source": {
            "kind": "reference",
            "provider": "ensembl",
            "release": "116",
            "species": "homo_sapiens",
            "assembly": "GRCh38",
            "member": "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
          },
          "size_bytes": 5400,
          "sha256": "f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574"
        }
      }
    }
    ```

??? example "Empty project files (`mona init` / empty `mona lock`)"

    ```toml title="mona.toml"
    version = 5
    input = []
    ```

    ```json title="mona.lock"
    {
      "lock_version": 5,
      "files": {}
    }
    ```

---

## `mona.toml` schema

`mona.toml` is a UTF-8 TOML document. Unknown keys at any level are rejected as schema errors (exit `2`).

### Top-level fields

| Key | Type | Required | Description |
| --- | --- | --- | --- |
| `version` | integer | Yes | Must be integer `5` (not a string or float). Format 4 and earlier are rejected explicitly. |
| `input` | array of tables | Yes | List of `[[input]]` declarations. Must be `input = []` when empty. |

### `[[input]]` entry fields

Each element of `input` represents one file that the analysis opens at `out`:

| Key | Type | Required | Description |
| --- | --- | --- | --- |
| `out` | string | Yes | Unique, safe project-relative destination path including filename (see [Path rules](#path-rules)). |
| `source` | table | Yes | Concrete acquisition recipe validated by [`source.kind`](#source-schemas). |

---

## `source` schemas

Every `source` table requires `kind`, which must be `"local"`, `"url"`, `"reads"`, or `"reference"`. Unknown keys, missing required fields, and search/display metadata (such as queries, labels, or resolved mirror URLs) are rejected.

### `kind = "local"`

Declares a file supplied independently by the researcher at `out`.

| Key | Type | Required | Constraints |
| --- | --- | --- | --- |
| `kind` | string | Yes | Must be `"local"`. No other keys are allowed. |

```toml title="mona.toml"
version = 5

[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "local" }
```

### `kind = "url"`

Declares one file retrieved from a shareable HTTP, HTTPS, or FTP URL.

| Key | Type | Required | Constraints |
| --- | --- | --- | --- |
| `kind` | string | Yes | Must be `"url"`. |
| `url` | string | Yes | Public HTTP, HTTPS, or FTP URL passing [shareable URL rules](#shareable-url-rules). |
| `checksum` | string | No | Expected transfer digest: `md5:<32 hex>` or `sha256:<64 hex>`, normalized to lowercase. |

!!! note "`url` field restriction"
    The `url` field is **only** allowed when `kind = "url"`. It is forbidden on `local`, `reads`, and `reference` sources.

```toml title="mona.toml"
version = 5

[[input]]
out = "refs/hg38.chrom.sizes"
source = { kind = "url", url = "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes", checksum = "md5:c42e9f75fff906c6a7143cb2fac86602" }
```

### `kind = "reads"`

Declares one member file from a public sequencing run at ENA or NCBI. Paired mates and extra files each use their own `[[input]]` entry.

| Key | Type | Required | Constraints |
| --- | --- | --- | --- |
| `kind` | string | Yes | Must be `"reads"`. |
| `archive` | string | Yes | `"ena"` or `"ncbi"`. |
| `run` | string | Yes | Run accession matching `^[SED]RR[0-9]+$`. |
| `distribution` | string | Yes | ENA: `"ena_fastq"`, `"submitted"`, or `"sra"`. NCBI: `"submitted"` or `"sra"`. |
| `member` | string | Yes | Exact safe relative filename within the run's distribution. |

!!! note "`distribution` field restriction"
    The `distribution` field is **only** allowed (and required) when `kind = "reads"`. It is forbidden on `reference`, `local`, and `url` sources.

```toml title="mona.toml"
version = 5

[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_1.fastq.gz" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_2.fastq.gz" }
```

### `kind = "reference"`

Declares one member file from a versioned reference distribution. Every `reference` source requires `kind = "reference"`, `provider`, `member`, and provider-specific version fields. Neither `distribution` nor `url` is allowed on `reference` sources.

Allowed `provider` values: `"gencode"`, `"ensembl"`, `"ncbi_refseq"`, `"ncbi_genbank"`.

=== "`gencode`"

    | Key | Type | Required | Constraints |
    | --- | --- | --- | --- |
    | `kind` | string | Yes | `"reference"` |
    | `provider` | string | Yes | `"gencode"` |
    | `release` | string | Yes | Matches `^[Mm]?[0-9]+[A-Za-z]?$`; normalized to uppercase first character and lowercase remainder (for example, `"46"`, `"M36"`, `"M35a"`). |
    | `member` | string | Yes | Safe relative member path within the GENCODE release directory. |

    ```toml title="mona.toml"
    version = 5

    [[input]]
    out = "refs/annotation.gtf.gz"

    [input.source]
    kind = "reference"
    provider = "gencode"
    release = "46"
    member = "gencode.v46.annotation.gtf.gz"
    ```

=== "`ensembl` (numbered)"

    For numbered Ensembl releases (for example, `"116"`), the exact canonical fields are `kind`, `provider`, `release`, `species`, `assembly`, and `member` (no `distribution`, `annotation`, `taxon`, or `url`).

    | Key | Type | Required | Constraints |
    | --- | --- | --- | --- |
    | `kind` | string | Yes | `"reference"` |
    | `provider` | string | Yes | `"ensembl"` |
    | `release` | string | Yes | Numeric release string matching `^[0-9]+$`. |
    | `species` | string | Yes | Ensembl species key matching `^[A-Za-z0-9_]+$`. |
    | `assembly` | string | Yes | Non-empty assembly identifier (for example, `"GRCh38"`). |
    | `member` | string | Yes | Safe relative member path beneath the release directory. |

    ```toml title="mona.toml"
    version = 5

    [[input]]
    out = "refs/mt.fa.gz"

    [input.source]
    kind = "reference"
    provider = "ensembl"
    release = "116"
    species = "homo_sapiens"
    assembly = "GRCh38"
    member = "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
    ```

=== "`ensembl` (integrated)"

    For Ensembl integrated calendar releases (for example, `"2025-07"`), `release` uses `YYYY-MM` form and selects an assembly build by accession and annotation provider.

    | Key | Type | Required | Constraints |
    | --- | --- | --- | --- |
    | `kind` | string | Yes | `"reference"` |
    | `provider` | string | Yes | `"ensembl"` |
    | `release` | string | Yes | Calendar release matching `^[0-9]{4}-(?:0[1-9]|1[0-2])$` (`YYYY-MM`). |
    | `assembly` | string | Yes | Versioned assembly accession matching `^GC[AF]_[0-9]{9}\.[1-9][0-9]*$`. |
    | `annotation_provider` | string | Yes | Single safe path component (no `/`). |
    | `build` | string | Yes | Integrated build matching `^[0-9]{4}_(?:0[1-9]|1[0-2])$` (`YYYY_MM`). |
    | `member` | string | Yes | Safe relative member path within the integrated build. |

    ```toml title="mona.toml"
    version = 5

    [[input]]
    out = "refs/genes.gtf.gz"

    [input.source]
    kind = "reference"
    provider = "ensembl"
    release = "2025-07"
    assembly = "GCA_000001405.29"
    annotation_provider = "ensembl"
    build = "2025_07"
    member = "geneset/2025_07/genes.gtf.gz"
    ```

=== "`ncbi_refseq` / `ncbi_genbank`"

    | Key | Type | Required | Constraints |
    | --- | --- | --- | --- |
    | `kind` | string | Yes | `"reference"` |
    | `provider` | string | Yes | `"ncbi_refseq"` or `"ncbi_genbank"` |
    | `assembly` | string | Yes | Versioned accession: `^GCF_[0-9]{9}\.[1-9][0-9]*$` for `ncbi_refseq`; `^GCA_[0-9]{9}\.[1-9][0-9]*$` for `ncbi_genbank`. |
    | `annotation` | string | No | Non-empty annotation distribution identifier when selecting a specific annotation set. |
    | `member` | string | Yes | Safe relative member path within the assembly distribution. |

    ```toml title="mona.toml"
    version = 5

    [[input]]
    out = "refs/grch38.fna.gz"

    [input.source]
    kind = "reference"
    provider = "ncbi_refseq"
    assembly = "GCF_000001405.40"
    annotation = "RS_2024_08"
    member = "GCF_000001405.40_GRCh38.p14_genomic.fna.gz"
    ```

---

## `mona.lock` schema

`mona.lock` is a UTF-8 JSON document. Duplicate object keys and non-standard JSON constants (`NaN`, `Infinity`, `-Infinity`) are rejected as schema errors (exit `2`).

### Top-level fields

| Key | Type | Required | Description |
| --- | --- | --- | --- |
| `lock_version` | integer | Yes | Must be integer `5` (not a string or float). Format 4 and earlier are rejected explicitly. |
| `files` | object | Yes | Map from each locked `out` path to its record object (`{}` when empty). |

### Record fields (`files[out]`)

Each record in `files` contains exactly these three keys:

| Key | Type | Required | Constraints |
| --- | --- | --- | --- |
| `source` | object | Yes | Normalized `source` object using the same schema as `mona.toml`. |
| `size_bytes` | integer | Yes | Nonnegative integer (`>= 0`; booleans rejected). |
| `sha256` | string | Yes | 64 hexadecimal digits (`^[0-9a-fA-F]{64}$`), serialized in lowercase without a `sha256:` prefix. |

### Deterministic serialization

`mona lock` serializes `mona.lock` deterministically so reordering identical declarations in `mona.toml` produces identical lock bytes:

- Records in `files` are sorted lexicographically by `out`.
- Record keys follow the fixed order `source`, `size_bytes`, `sha256`.
- `source` keys follow a fixed canonical order per `kind` and `provider` (`kind`, `url`, `checksum`; `kind`, `archive`, `run`, `distribution`, `member`; `kind`, `provider`, provider-specific fields, `member`).
- JSON is formatted with 2-space indentation, `ensure_ascii=False`, `allow_nan=False`, and a single trailing newline.
- Timestamps, host metadata, machine paths, and transient archive mirror URLs are excluded.

### Source comparison

`mona status` and `mona restore` determine whether `mona.toml` and `mona.lock` agree on an entry by comparing `out` literally and comparing the normalized `source` objects:

- Formatting differences in `mona.toml` (comments, entry ordering, key ordering, inline tables versus `[input.source]` tables) do not affect comparison.
- Normalized fields (`checksum` lowercase hex and `gencode` `release` casing) compare after normalization.
- `url` strings are compared literally.

---

## Validation and compatibility rules

### Path rules

Both `out` (in `mona.toml` and `mona.lock`) and `source.member` must satisfy all of the following rules:

- Non-empty UTF-8 string containing non-whitespace characters, with no control characters (`U+0000`–`U+001F`, `U+007F`) and no UTF-16 surrogates (`U+D800`–`U+DFFF`).
- Forward slashes (`/`) only; backslashes (`\`) are rejected.
- No empty segments (no leading `/`, trailing `/`, or `//`), no `.` or `..` segments, and no colons (`:`).
- No path segment may contain `<`, `>`, `"`, `|`, `?`, or `*`, end with `.` or space, or have a stem (before the first `.`, with trailing spaces stripped, case-insensitive) matching a Windows/DOS reserved device name: `CON`, `PRN`, `AUX`, `NUL`, `CONIN$`, `CONOUT$`, `COM1`–`COM9`, `COM¹`, `COM²`, `COM³`, `LPT1`–`LPT9`, `LPT¹`, `LPT²`, or `LPT³`.

### Project confinement and reserved paths

Destination paths (`out`) are additionally checked against the project root and other entries:

- **Confinement**: When resolved (including symlinks), `out` must stay strictly inside the project root; it cannot equal or escape the project directory, and symlink loops are rejected.
- **Reserved names**: `out` cannot use `mona.toml`, `mona.lock`, `.mona.toml.*`, or `.mona.lock.*` at the project root (case-insensitive), or contain any path component starting with `.mona-stage-`.
- **Collisions**: Within `mona.toml`, within `mona.lock`, and across carried + newly selected entries during `mona lock OUT ...`, no two `out` paths may be duplicates or ancestor-descendant paths under `os.path.normcase` (both lexically and after symlink resolution).

### Shareable URL rules

`source.url` (for `kind = "url"`) must be a public, unauthenticated URL:

- Scheme must be `http`, `https`, or `ftp`, with a non-empty hostname and non-zero port.
- Cannot contain userinfo (`user@` or `user:pass@`), URL fragments (`#...`), whitespace, control characters, or backslashes.
- Query parameter keys (split on `&` or `;`, case-insensitive with `-` normalized to `_`) cannot match credential or signature keys (`access_key`, `access_token`, `accesskey`, `accesstoken`, `apikey`, `api_key`, `auth`, `authorization`, `awsaccesskeyid`, `client_secret`, `credential`, `credentials`, `expires`, `googleaccessid`, `jwt`, `key_pair_id`, `oauth_token`, `password`, `policy`, `refresh_token`, `sas`, `security_token`, `sig`, `signature`, `token`) or start with `x_amz_`, `x_goog_`, or `x_ms_`.

### Checksum normalization

`source.checksum` (optional on `kind = "url"`) must match `^(?:md5:[0-9a-fA-F]{32}|sha256:[0-9a-fA-F]{64})$` and is normalized to lowercase during registration, manifest parsing, lock serialization, and comparison.

### Format compatibility

Format 5 (`version = 5` in `mona.toml`, `"lock_version": 5` in `mona.lock`) is strictly required. When reading either file, `mona` validates the version field and full schema before accessing data files, transferring remote bytes, or writing project metadata, and rejects format 4 and earlier with exit `2`.
