# Security policy

## Reporting a vulnerability

Do not open a public issue. Use **Security > Report a vulnerability** on this repository
(GitHub private vulnerability reporting). Include what you found, how to reproduce it and the
impact you expect. We acknowledge reports within two business days.

## What this repository does by default

It follows the Valxel platform's repo standards (agentic-sdlc `config/repos.yaml`):

- Pull requests only into `main`, squash merges, linear history, signed commits; `test (3.11)` and
  `test (3.13)` required; no force pushes or branch deletion. Release tags (`v*`) can't be moved.
- Secret scanning with push protection; Dependabot alerts and security updates; CodeQL, Semgrep
  and gitleaks (`security` workflow).

## Handling estate data

This tool reads customers' source code. Never commit a customer's code, estate graph or
findings, in tests, fixtures, logs or screenshots: use public sample repositories only.
