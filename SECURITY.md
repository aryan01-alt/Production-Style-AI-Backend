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

## Security Scope & Deployment Notes

- **Private service isolation:** `rag-backend` (port `8000`) has no authentication of its own and must never be exposed publicly. All client traffic must go through `llm-gateway` (port `9000`).
- **Secrets management:** Never commit `.env` files, API keys, `ADMIN_TOKEN`, or `TUNNEL_TOKEN`.
- **Static & dependency checks:** Both services are audited with Bandit (`-ll`) and `npm audit` for the `/demo` test suite.
