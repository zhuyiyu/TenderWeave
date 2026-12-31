# Third-Party Notices

TenderWeave（织标）v1.0.1 is released under the Apache License 2.0 (Apache-2.0, see `LICENSE`). The following third-party software remains governed by its respective license.

## Python runtime dependencies

The default runtime dependency set (22 direct dependencies; locked in `uv.lock`, all sourced from public PyPI) uses permissive or weak-copyleft licenses only: Apache-2.0, BSD-2-Clause, BSD-3-Clause, CNRI-Python (via `regex`, licensed `Apache-2.0 AND CNRI-Python`), ISC, MIT, MIT-0 (`cffi`), MIT-CMU (`pillow`), MPL-2.0, PSF-2.0, and Unlicense. No AGPL, GPL, SSPL, or unknown-license package is required by the default installation.

Specific notices:

- `certifi` — Mozilla Public License 2.0 (MPL-2.0), bundled CA trust store.
- `regex` — `Apache-2.0 AND CNRI-Python` (used by tiktoken).
- `pillow` — MIT-CMU (image sanitization).
- `cffi` — MIT-0 (used by cryptography).
- `orjson` — `MPL-2.0 AND (Apache-2.0 OR MIT)`; installed package metadata declares this license expression (used by langgraph-sdk, langsmith, and optional langgraph-checkpoint-postgres).
- `defusedxml` — Python Software Foundation License 2.0 (PSF-2.0).
- `typing-extensions` — Python Software Foundation License 2.0 (PSF-2.0).
- `email-validator` — The Unlicense.
- `pyjwt` — MIT; present in the default runtime closure (also listed under the optional `[oidc]` extra).
- `colorama` — BSD-3-Clause; Windows-only conditional dependency of `typer`.
- `pywin32` — PSF-2.0; Windows-only conditional dependency of `mcp`.
- `httpx2-jsfetch` — BSD-3-Clause; Emscripten-only conditional dependency of `httpx2`, not installed on Linux, macOS, or Windows.

Build-time tooling (not part of the runtime closure):

- `hatchling` — MIT (build backend).
- `pathspec` — Mozilla Public License 2.0 (MPL-2.0) (build-time metadata dependency).

No MinerU source code, MinerU model weights, or `magic-pdf` / AGPL parser packages are vendored or required. The optional `plugin.mineru` integration is a pure HTTP client only.

## Optional PostgreSQL extra (`[postgres]`)

The optional `[postgres]` extra is dynamically imported only when PostgreSQL deployment mode is enabled and is not required for the default single-machine installation:

- `psycopg` — GNU Lesser General Public License v3.0 only (`LGPL-3.0-only`).
- `psycopg-binary` — GNU Lesser General Public License v3.0 only (`LGPL-3.0-only`).
- `psycopg-pool` — GNU Lesser General Public License v3.0 only (`LGPL-3.0-only`).
- `langgraph-checkpoint-postgres` — MIT.

These packages are installed as normal Python distributions, not vendored or copied into `src/` or the Wheel, so their own license files apply. They are disclosed here for transparency.

## Optional S3 extra (`[s3]`)

- `boto3` and `botocore` — Apache-2.0 (dynamically imported only when `GAW_BLOB_STORE=s3`).

## Optional OIDC extra (`[oidc]`)

- `pyjwt` — MIT (also present in the default runtime closure via FastMCP/authlib).

## Development extra (`[dev]`)

- `pytest`, `pgserver`, `ruff`, `basedpyright` — development and test tooling only; not required for runtime installation.

## Scope note

This Skill + CLI release does not include Node.js, Sidecar, or Web frontend dependencies. License information can be verified from `uv.lock` and the metadata of packages installed in the target environment.
