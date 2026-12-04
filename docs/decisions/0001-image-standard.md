# 0001: Adopting the bdc-assist image standard

Nov 30, 2026. Step 3 of `bdc-assist/ci` `STANDARD.md`. Packaging and CI, plus lockfile-only security upgrades; no application code changed.

| Choice | Why |
| --- | --- |
| `CMD` runs `sh -c 'exec uvicorn r_assist.api:app --host 0.0.0.0 --port ${PORT:-8000}'`. | Spec requires `PORT`; uvicorn has no `PORT` variable. `exec` makes uvicorn PID 1, so SIGTERM stops it cleanly (tested: exit 0). |
| Existing `GET /health` kept as the health endpoint. | Spec: keep an existing one and declare it in the chart. |
| Config folders (`config/`, `examples/bdc`) ship in the image and `CONFIG_DIR` picks one. Deployments set addresses with `<SERVER>_URL` env vars and may mount YAML (a single `mcp_servers.yaml`, or a whole YAML-only bot folder); Python config files are never mounted. | `examples/bdc` holds code (`nodes.py`, `interceptors.py`) that must be scanned and signed, while r-assist must stay redeployable with another server list or as another assistant. `STANDARD.md` amended in bdc-assist/ci#4 and bdc-assist/ci#6 (raised in review of this PR). Tested: in-image `CONFIG_DIR` + `R_DOC_MCP_URL` reaches a bdc-doc-mcp container; a mounted `mcp_servers.yaml` (doc server only) gives the BDC bot with no MCP errors; `examples/fastapi` mounted as `CONFIG_DIR` runs as "FastAPI Assist". |
| Lockfile upgrades: `certifi` 2026.7.22 → 2026.11.20, `pyasn1` 0.6.4 → 0.6.5, `urllib3` 2.7.0 → 2.8.0 (all transitive). | Trivy: `certifi` had a fixable CRITICAL (GHSA-6q48-6c7w-9gw2), which fails the image build; the other two had fixable HIGHs. Tests pass (116). |
| Ruff findings ignored per file, not fixed. | They predate CI (ruff 0.17 defaults); fixing them changes code. New files get the full rule set. |
| `.gitignore` whitelists `.dockerignore` and `.github`. | Its `/.*` rule would otherwise keep both out of git. |
| Package name stays `r-assist`. | Renaming is a step 6 question in the spec. |
