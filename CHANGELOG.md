# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] — 2026-12-23

### Removed

- **Python 3.10.** The check needs Python 3.11 or later in the environment it
  runs in; Python 3.10 reached its end of life in October 2026. 0.2.0 is the
  last release that supports it, so a drift job still on 3.10 keeps that pin. On
  an older Python the check stops with exit 2 and says so.
- **The `tomli` fallback.** `pyproject.toml` is read with the standard library's
  `tomllib`, so `packaging` is the only package the environment has to contain.

## [0.2.0] — 2026-12-07

### Added

- **A ceiling a direct dependency's own release declares is reported, not
  failed.** When the installed release of a direct dependency, read with the
  extras the project asks of it, excludes the newer release of another direct
  dependency, and nothing below that ceiling was missed, the hold is listed under
  "Capped upstream" with the requirement that caps it, as a notice, and the step
  passes. `pydantic-ai-slim` 2.78 capping `[mcp]` at `fastmcp-slim<4.2.6` is the
  case: no declaration in the consumer can lift it. When upstream lifts the
  ceiling, the next run fails as an ordinary hold. A newer dependency release
  that conflicts with what the project declares still fails, since no installed
  release excludes it.

## [0.1.0] — 2026-10-06

### Added

- **A composite action that fails a drift job when an unpinned resolve holds a
  direct dependency below its newest release, and names the requirement that
  holds it.** A resolver that cannot reach a release backs off to one it can
  and logs an ordinary update, so the suite passes against a version nobody
  chose. That is how a drift job stayed green with `pydantic-ai-slim` at 2.46
  and 2.54 published.
  - Every direct requirement (dependencies, extras, dependency groups and uv's
    `dev-dependencies`, with markers that name an extra treated as that extra)
    is compared with the newest final, unyanked release that admits the
    running Python and satisfies what the project declares, including
    `[tool.uv]` constraints and overrides.
  - A release younger than `min-age-days` (default 7, the Dependabot cooldown)
    is reported as a notice and never fails the step.
  - Each hold is explained by re-locking with the newer release required, which
    makes uv print its derivation.
  - The report goes to a file (the `report` output, which is set even when the
    step fails), to the job summary and to annotations.
  - A check that could not look (an index that cannot be reached or read, an
    unparseable requirement, an environment without `packaging`, or one where
    nothing declared is installed) exits 2 and never passes. Reading the index
    is retried twice first.

[Unreleased]: https://github.com/Artui/held-back-check/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/Artui/held-back-check/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Artui/held-back-check/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Artui/held-back-check/compare/v0.0.0...v0.1.0
