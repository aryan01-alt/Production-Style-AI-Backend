# Security Policy

## Supported Versions

Security updates are applied to the latest code on the `main` branch.

| Branch / Version | Supported          |
| ---------------- | ------------------ |
| `main` (latest)  | :white_check_mark: |
| Older commits    | :x:                |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report them privately using GitHub's **Security Advisories** feature:
1. Go to the **Security** tab of this repository.
2. Click **Advisories** → **Report a vulnerability**.
3. Include a clear description of the issue, steps to reproduce, and any potential impact.

You can expect an initial acknowledgement within **72 hours**, followed by status updates as the issue is investigated and patched.

## Security Architecture & Deployment Guardrails

- **Service isolation:** `rag-backend` has no authentication of its own and stays internal-only (`expose: 8000` in Docker Compose). Never publish port `8000` publicly.
- **Loopback binding & Tunneling:** `llm-gateway` loads configuration via `env_file:` and binds to `127.0.0.1:9000` when deployed behind a named Cloudflare Tunnel. Enable `TRUST_CLOUDFLARE_HEADERS=true` only in this loopback + tunnel setup so IP-based rate limits read `CF-Connecting-IP` safely.
- **API keys & role separation:** Keys are stored as SHA-256 hashes in SQLite (`gateway.db`). Self-serve `demo` keys (`POST /demo/key`) are time-limited, quota-capped, and restricted from destructive/admin routes (`403` on `DELETE /rag/documents/...`, `/v1/chat`, and overwriting existing filenames).
- **Secrets management:** Never commit `.env` files, API keys, `ADMIN_TOKEN`, `TUNNEL_TOKEN`, or `gateway.db`. Rotate credentials immediately if exposed.

## Automated Security Checks

- **Static analysis:** Both `rag-backend` and `llm-gateway` are scanned with Bandit (`-ll`), with inline `# nosec B608` annotations scoped strictly to hardcoded-constant SQL queries in `db.py`.
- **Dependency auditing:** Frontend test dependencies (`llm-gateway/llm-gateway/tests/frontend`) are audited with `npm audit` alongside `pytest` and demo UI test suites.
