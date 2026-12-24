# AFK LocalAI documentation

This directory contains release records, product contracts, design records, and
focused technical guides for AFK AI for Windows.

For the normal public Beta entry point, start with the repository
[README](../README.md). For help, use [SUPPORT.md](../SUPPORT.md). Security
reports belong in [SECURITY.md](../SECURITY.md).

## Public references

| Document | Purpose |
|---|---|
| [Prerelease 0.2.0-rc1](releases/0.2.0-rc1.md) | Published EXE identity, qualification status, and known limitations |
| [Tester prerelease 0.2.0-rc2](releases/0.2.0-rc2.md) | GitHub-only EXE identity, changes since rc1, and checks still missing |
| [Beta 0.1.7rc1](releases/0.1.7rc1.md) | Historical CMD candidate |
| [Installer guide](../installer/README.md) | Bootstrap and installer architecture |
| [Virtualization and Docker preflight](design/virtualization-docker-preflight.md) | Reviewed first-run classification and recovery contract |
| [WebBrain guide](webbrain.md) | Browser and search integration, privacy boundary, and network behaviour |

## Current source-candidate records

These contracts describe source behavior, which may include work after the
published `0.2.0-rc1` EXE. The named release record identifies the public bytes;
source activity does not update the website pin or certify a new installer.

| Document | Purpose |
|---|---|
| [0.2.0-rc1 prerelease notes](releases/0.2.0-rc1.md) | Public bytes, qualification policy, and external-machine gap |
| [Install, upgrade, and uninstall](install-upgrade-uninstall.md) | Program/state locations and lifecycle boundaries |
| [Windows distribution](../installer/README.md) | Native shell, Inno package, deterministic payload, and release discipline |
| [Product shell and app-owned runtime](design/product-shell-runtime.md) | Status contract, Open Chat gate, bundled Python trust chain, ownership categories, diagnostics privacy |
| [Compose project identity](design/compose-project-identity.md) | AFK-owned container, network, volume, and backend-health boundary |
| [Clean-machine first run](design/clean-machine-first-run-qualification.md) | Qualification checklist and unproven clean-machine path |

## Design records

`design/` contains reviewed behavioural or architecture contracts for
safety-sensitive subsystems.

A design record explains intended behaviour. It is not proof that every part of
the design is present in the pinned public candidate. Check the code, tests,
release record, and relevant pull request before making a runtime claim.

## Release records

`releases/` describes named candidates. Release records are historical.
Development branches and open pull requests can move ahead of the
website-pinned Beta without changing what users download.

## Engineering plans

`superpowers/specs/` and `superpowers/plans/` contain implementation
specifications and execution plans used during development. They are engineering
records, not setup instructions or release promises. Current code, tests,
accepted contracts, and release evidence take precedence over older plans.

## Documentation standard

Public documentation should:

- use **AFK AI** for the current public Beta and preserve exact **AFK LocalAI**
  identifiers used by the `0.2.0-rc1` source candidate
- use professional literal status language such as **Beta** or **Release candidate**
  and keep the exact version/tag separate from the status label
- separate the website-pinned public download from source candidates and open
  pull requests
- separate local model inference from setup, downloads, updates, and optional
  web search that use the internet
- state only tests, deployments, and hardware paths that were actually observed
- keep release pins and supported-platform claims exact
- keep credentials, private paths, machine identifiers, chats, prompts,
  documents, and unrelated diagnostics out of examples
- mark historical and experimental material clearly

When a document becomes historical, keep the record intact and label it rather
than rewriting the past to match current development.
