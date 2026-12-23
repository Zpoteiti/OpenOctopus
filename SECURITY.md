# Security Policy

## Supported versions

Security fixes are provided for the latest `main` branch and the latest `v*`
release. The legacy `archive/v1` branch and `v0.1.0-demo` tag are unsupported
and will not receive security updates.

## Reporting a vulnerability

Please report security issues **privately** — never open a public issue,
discussion, or pull request containing exploit details.

Use GitHub Security Advisories ("Report a vulnerability" under the repository's
Security tab) to start a private disclosure. Include:

- a clear description of the issue and its impact;
- steps to reproduce or a minimal proof of concept;
- affected version/commit and deployment mode (`local`, self-hosted prod, etc.);
- any suggested mitigation or fix.

Please avoid accessing data that does not belong to you, degrading service for
other users, or publishing details before a fix is available.

## High-priority scope

We especially welcome reports involving:

- **Device remote execution** (`exec.run`) and local file access boundaries;
- **Desktop control** consent prompts, confirmation flow, and kill-switch;
- **Ed25519 server identity** verification, key derivation/pinning, and device
  pairing (including credential issuance and replay resistance);
- **Credential encryption** (`OVO_MODEL_SECRET_KEY`, model API keys at rest)
  and secret handling in configuration/logs;
- **Multi-tenant isolation** — organization, team, and RBAC authorization
  boundaries across REST, SSE, NATS, and device RPC;
- **MCP SSRF/OAuth guards** — private-URL blocking, redirect handling, and
  OAuth 2.1 token/consent boundaries.

## Response expectations

This is an open-source project maintained on a best-effort basis. We aim to
acknowledge reports promptly, investigate and validate the issue, and
coordinate a fix and disclosure timeline with the reporter. We will credit
reporters who wish to be acknowledged once a fix is released.
