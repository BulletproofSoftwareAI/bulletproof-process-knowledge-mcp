# Software Bill of Materials (SBOM)

> **1.0.10 (2027-01-01):** no dependency changed. The CycloneDX root component version was set to 1.0.10; the component list is the one of 1.0.9.
>
> **1.0.9 (2026-12-19):** one dependency changed: `filelock` 4.2.1 → 4.3.0 (its component, purl and wheel sha256 are updated in place). The CycloneDX root component version was set to 1.0.9; the rest of the component list is the 1.0.3 one.
>
> **1.0.8 (2026-12-11):** no dependency changed. The CycloneDX root component version was set to 1.0.8; the component list is the 1.0.3 one.
>
> **1.0.7 (2026-11-28):** no dependency changed. The CycloneDX root component version was set to 1.0.7; the component list is the 1.0.3 one.
>
> **1.0.6 (2026-11-23):** no dependency changed. The CycloneDX root component version was set to 1.0.6; the component list is the 1.0.3 one.
>
> **1.0.5 (2026-11-17):** no dependency changed. The CycloneDX root component version was set to 1.0.5; the component list is the 1.0.3 one.
>
> **1.0.4 (2026-11-14):** no dependency changed. The CycloneDX root component version was set to 1.0.4; the component list is the 1.0.3 one.
>
> **1.0.3 (2026-11-04):** security bumps mcp 1.28.1 → 1.30.0 (direct), h2 4.4.0 → 4.4.1 and PyJWT 2.14.0 → 2.15.1 (transitive); still 55 packages. In the CycloneDX file only those three components, the dependency refs that name them and the root version (1.0.3) changed; the three components were regenerated with the command below and given the PyPI digest of their pure wheel.
>
> **1.0.2 (2026-11-04):** no dependency changed. The CycloneDX root component version was set to 1.0.2; the component list is the 1.0.1 one.
>
> **1.0.1 (2026-10-29):** the tables below were updated for qdrant-client 1.20.0 / fastembed 0.9.1. The machine-readable [`process-knowledge-mcp.cyclonedx.json`](process-knowledge-mcp.cyclonedx.json) was regenerated for 1.0.1: its root component is `bulletproof-process-knowledge-mcp` 1.0.1, and it lists the 55 packages of [`requirements.lock.txt`](../requirements.lock.txt), including the 2026-10-29 security bumps (pillow 13.0.0, PyJWT 2.14.0, cryptography 50.0.0, urllib3 2.8.0, filelock 4.2.1, certifi 2026.10.18).

This project is a single-file Python MCP server. Its dependency surface is the
five direct packages declared in [`requirements.txt`](../requirements.txt), plus
their transitive closure (pulled in at `pip install` time). Below is the
**direct** dependency inventory with license and version data.

## Direct dependencies

`requirements.txt` uses **exact pins** (`==`). The full transitive tree — 55
packages — is pinned in [`requirements.lock.txt`](../requirements.lock.txt); a
fresh venv installed from that lockfile reproduces byte-identically.

| Package | Pinned | License | Role |
|---------|--------|---------|------|
| `mcp` | 1.30.0 | MIT | MCP server SDK (stdio transport, tool wiring) |
| `qdrant-client[fastembed]` | 1.20.0 | Apache-2.0 | Qdrant client; the `fastembed` extra supplies embeddings |
| `pydantic` | 2.13.4 | MIT | Tool-input validation |
| `pyyaml` (`PyYAML`) | 6.0.3 | MIT | Loads the knowledge `_schema.yaml` |
| `requests` | 2.34.2 | Apache-2.0 | HTTP calls to Qdrant and the optional audit bus |

Embeddings arrive through the `qdrant-client[fastembed]` extra rather than a
separate top-level dependency:

| Package | Pinned | License | Role |
|---------|--------|---------|------|
| `fastembed` | 0.9.1 | Apache-2.0 | ONNX-runtime embeddings (`all-MiniLM-L6-v2`, 384-dim) |
| `onnxruntime` | 1.28.0 | MIT | Inference engine |
| `tokenizers` | 0.23.1 | Apache-2.0 | Rust tokenizer |

### License distribution (direct)

| License | Count | Packages |
|---------|-------|----------|
| MIT | 3 | `mcp`, `pydantic`, `PyYAML` |
| Apache-2.0 | 2 | `qdrant-client`, `requests` |

Both MIT and Apache-2.0 are permissive and compatible with this project's
Apache-2.0 license.

## Why not `sentence-transformers`

Embeddings previously came from `sentence-transformers`, which pulls in `torch`
and `transformers`. That stack carried **13 vulnerabilities (8 HIGH / 5 MEDIUM)
with no fix available at any version** — CVE-2026-4538, CVE-2025-14921/-14924/
-14926/-14927/-14928/-14929/-14930 and others, covering *Deserialization of
Untrusted Data* and *Arbitrary Code Injection*. These are inherent
pickle/model-loading risks present in the newest releases, not defects awaiting
patches.

`fastembed` serves the **same model** on ONNX runtime with no torch in its
dependency tree, which removes all 13 findings. Vector output is unchanged:

| Property | Result |
|---|---|
| Dimensions | 384 (unchanged) |
| Cosine similarity vs previous vectors | **1.00000000** |
| Max element delta | 1.3e-07 (float32 rounding) |
| L2 norm | 1.000000 |

**Existing Qdrant collections remain valid — no re-indexing is required.**
The install also shrank from 71 packages to 55, and no longer downloads a
~2 GB torch wheel.

## Transitive dependencies

55 packages total, pinned in `requirements.lock.txt`. The heaviest contributors
are `onnxruntime` (inference), `tokenizers` (Rust), and `numpy`. Licensing is
predominantly MIT / Apache-2.0 / BSD.

How the committed CycloneDX file was produced (1.0.1, 2026-10-29). Keep the
generator out of the scanned environment, or it lists itself:

```bash
# 1. Environment to describe: exactly the lock (uv creates venvs without pip).
uv venv --python 3.12 sbom-target
uv pip install --python sbom-target/bin/python \
  --require-hashes --only-binary :all: -r requirements.lock.txt
# 2. The generator, in its own venv.
uv venv --python 3.12 cdx-tool
uv pip install --python cdx-tool/bin/python cyclonedx-bom==7.3.1
# 3. root.toml: a PEP 621 [project] table (name bulletproof-process-knowledge-mcp,
#    version = __version__ from server.py, license Apache-2.0, the five direct pins).
cdx-tool/bin/cyclonedx-py environment --pyproject root.toml --mc-type application \
  --sv 1.6 --of JSON --output-reproducible --validate \
  -o docs/process-knowledge-mcp.cyclonedx.json sbom-target/bin/python
```

Then each component gets one SHA-256: the publisher's digest from the PyPI JSON
API for a single artifact, recorded in a `bulletproof:hash-source` property.
The artifact is the pure wheel (`*-none-any.whl`) if there is one, else the
CPython 3.12/abi3 manylinux x86_64 wheel, else the sdist. Every recorded digest
is also present in `requirements.lock.txt`. The file validates against the
CycloneDX 1.6 schema.

> The dependency set is now pinned and platform-stable, so a committed
> CycloneDX artifact would be meaningful — unlike the previous ML stack, whose
> transitive closure varied by platform (CPU vs. CUDA `torch` wheels).

## Base image

The Docker image is built `FROM python:3.12-slim` (Debian slim). Every
dependency ships a wheel, so no compiler toolchain is installed. OS packages are
upgraded at build time and pip is removed from the runtime image. The container
runs as a non-root user (`appuser`, UID 10001). Base-OS findings with no
upstream fix are listed in [SECURITY-ACCEPTED-RISK.md](SECURITY-ACCEPTED-RISK.md).

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
