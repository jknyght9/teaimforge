# Security policy

## Reporting a vulnerability

Please report vulnerabilities **privately** through GitHub's private
vulnerability reporting: on this repository, open the **Security** tab and choose
**Report a vulnerability**.

Do not open a public issue, pull request or discussion about a vulnerability.

Include what you can:

- The affected version or commit
- What an attacker can do, and under what conditions
- Steps or a minimal proof of concept to reproduce it
- Any suggested fix

## What happens next

| Step | Target |
|---|---|
| Acknowledgement | Within 3 business days |
| Initial assessment and severity | Within 7 days |
| Fix for Critical or High | As soon as possible; work on it takes priority over everything else |
| Fix for Medium | Within 15 days of confirmation |
| Fix for Low | Within 30 days of confirmation |

Severity follows the CVSS v4.0 qualitative scale. Details stay private until a
fixed release is available. A security advisory is then published, crediting
you unless you prefer otherwise.

## Supported versions

Until version 1.0, only the latest release receives security fixes.

## Scope

In scope: the `teaimforge` package (event log and its secret check,
configuration, command-line engine, MCP server and signed identity, the
identity, lane-guard, charter and notify hooks, walls, gates, autonomy and
standing approvals, archive, backup and restore, and the team template that
`new-team` writes) and its release artifacts. The example team in `examples/`
is in scope where it shows how the core is meant to be used.

Out of scope: a vulnerability in a team plugin built on teaimforge that is not
in teaimforge itself (report it to that plugin's repository), and vulnerabilities
in third-party dependencies that are already publicly known (report those
upstream; we track them automatically).
