"""Fail when an unpinned resolve holds a direct dependency below its newest release.

A scheduled drift job resolves the newest versions ``pyproject.toml`` allows
(``uv lock --upgrade``) and runs the suite. That answers "does the newest
*resolvable* set still pass", and it is silent on a second question: whether the
newest resolvable set is the newest *released* one. A resolver that cannot reach
a release does not fail. It backs off to an older version that does resolve,
logs an ordinary ``Updated`` line, and the suite passes against something nobody
chose.

That is not hypothetical. From 2.47, ``pydantic-ai-slim[ag-ui]`` declares
``ag-ui-protocol<1`` while django-ag-ui requires ``ag-ui-protocol>=1.0``, so every
unpinned resolve there stopped at slim 2.46 and the drift run went green with
2.54 on PyPI. Nothing in that project declared the ceiling: it was inherited
from another distribution's extra, which is exactly the kind of ceiling a drift
job exists to measure, and the kind it could not see.

For every **direct** requirement -- ``[project]`` dependencies, every extra and
every dependency group (uv's ``dev-dependencies`` among them), because a drift
job installs all of them -- this
compares the version installed in the synced environment with the newest
release that:

- is final: no pre-release, dev release or yanked file;
- admits the running Python. A drift job runs on the newest Python, and a
  release that has not reached it is not held back by anything the project
  declares;
- satisfies every specifier this project declares for the name, so a ceiling we
  wrote down (``<3``) is honoured. Declaring one, with a comment saying why, is
  how a hold is *accepted* rather than silenced;
- is at least ``--min-age-days`` old.

The age window exists because this script and the resolver read the index at
different moments, and a release published minutes ago can be visible to one and
not the other -- the same CDN lag the floor gate trips over. The default of seven
days is the Dependabot cooldown: a release younger than that would not have been
adopted here anyway, and on a weekly schedule it delays a real report by at most
one run. A newer release still inside the window is reported as a notice and
never fails the job, so it is visible without flapping.

A hold that a direct dependency's installed release explains -- it declares a
ceiling, under the extras this project asks of it, that excludes the newer
release, and nothing below the ceiling was missed -- is reported as a notice and
does not fail. Upstream wrote that ceiling down and is where it is lifted; the
case above is untouched, because there no installed release excludes the newer.

For each hold the resolver is asked why, by re-locking with that release
required (``uv lock --dry-run --upgrade-package 'name==X'``). uv's derivation
names the requirement that excludes it. ``uv tree --invert`` cannot: the
excluding constraint usually belongs to the *newer* version of some other
distribution, which by construction never appears in the lock.

Direct only, on purpose. A transitive dependency held back is reported by the
repository that declares the conflicting pair, which is also the one that can
fix it; a project downstream of that would see the same hold and could do
nothing about it but pin.

Run it inside the synced environment, since the installed versions and the
interpreter are what it measures. ``action.yml`` does exactly this::

    uv run --no-sync python check_held_back.py --report held-back.md

Exit status: 0 when nothing is held back, 1 when something is, 2 when the check
could not look -- an unreadable index, an unparseable requirement, or an
environment that has none of the declared dependencies installed. A check that
passes when it could not look is the failure it exists to prevent.
"""

from __future__ import annotations

import argparse
import datetime
import http.client
import importlib.metadata
import json
import os
import pathlib
import platform
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any

# The script runs in the project's own environment, because what it measures is
# what that environment installed, so its imports have to be there already.
# pytest brings ``packaging``, and ``tomli`` on 3.10, so a project that runs a
# suite has both; one that does not declares them in a dependency group. Said
# plainly, because a traceback ending in ``ModuleNotFoundError`` reads like a
# defect in the check rather than in where it was run.
try:
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.utils import (
        InvalidSdistFilename,
        InvalidWheelFilename,
        NormalizedName,
        canonicalize_name,
        parse_sdist_filename,
        parse_wheel_filename,
    )
    from packaging.version import InvalidVersion, Version

    # Guarded here rather than by a version check, so the tests can take both
    # arms on any Python. ty assumes the 3.10 floor, where the first does not
    # resolve, which is the case the second one is for.
    try:
        import tomllib  # ty: ignore[import-not-found]
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
except ModuleNotFoundError as missing:
    print(
        f"::error title=held-back-check cannot run::{missing} in {sys.executable}. The "
        "check runs in the project's synced environment, so declare packaging there, "
        "and tomli on Python 3.10, in a dependency group.",
        file=sys.stderr,
    )
    raise SystemExit(2) from missing

# The simple API, in its JSON form, is what uv itself reads, so the two answer
# from the same source. PyPI's ``/pypi/<name>/json`` is a different cache whose
# ``info.version`` has been seen lagging the simple index by minutes.
INDEX = "https://pypi.org/simple"
ACCEPT = "application/vnd.pypi.simple.v1+json"


class CannotCheck(Exception):
    """The check could not look, which must never read as a pass."""


@dataclass(frozen=True)
class Release:
    version: Version
    published: datetime.datetime


@dataclass(frozen=True)
class Finding:
    name: NormalizedName
    installed: Version
    newest: Release | None
    settled: Release | None
    # The requirements of installed direct dependencies that exclude ``settled``:
    # a ceiling upstream declared on its own release, reported and not failed.
    caps: tuple[str, ...] = ()

    @property
    def held(self) -> bool:
        """Installed below a release that is outside the age window."""
        return self.settled is not None and self.installed < self.settled.version

    @property
    def fresh(self) -> bool:
        """Installed below a release that is still inside the age window, and nothing older."""
        return not self.held and self.newest is not None and self.installed < self.newest.version

    @property
    def failing(self) -> bool:
        """Held, and not by a ceiling a direct dependency's installed release declares."""
        return self.held and not self.caps


def declared_requirements(pyproject: dict[str, Any]) -> Iterator[str]:
    """Every requirement string the drift job installs directly.

    That is the job's ``uv sync --all-groups --all-extras``: the project's own
    dependencies, every extra, and every dependency group. A dev-only group is
    in scope on purpose -- when it holds a runtime dependency back, the suite
    tests an older release than a consumer installs, which is the gap itself.
    """
    project = pyproject.get("project", {})
    yield from project.get("dependencies", [])
    for extra in project.get("optional-dependencies", {}).values():
        yield from extra
    for group in pyproject.get("dependency-groups", {}).values():
        # An ``{include-group = ...}`` entry is skipped rather than followed:
        # every group is walked here anyway, the included one with the rest.
        yield from (entry for entry in group if isinstance(entry, str))
    # uv's older spelling of the ``dev`` group, which it still installs as one.
    # Skipping it would leave every requirement there unchecked and the step
    # green, which is the failure this exists to prevent.
    yield from pyproject.get("tool", {}).get("uv", {}).get("dev-dependencies", [])


def declared_bounds(pyproject: dict[str, Any]) -> dict[NormalizedName, SpecifierSet]:
    """The intersection of everything this project declares, per direct dependency.

    The intersection, because ``--all-extras --all-groups`` installs every
    occurrence at once: ``pydantic-ai-slim>=2.37,<3`` in the dependencies and
    ``pydantic-ai-slim[anthropic]>=2.33,<3`` in an extra both bind the same
    install. A requirement whose marker excludes this interpreter binds nothing.

    uv's ``constraint-dependencies`` narrow that, and its
    ``override-dependencies`` replace it, because that is what each does to the
    resolve. A constraint is the place to accept a hold without publishing a
    ceiling to consumers. Neither adds a name: a constraint on a transitive
    dependency is not a direct requirement.
    """
    project = pyproject.get("project", {})
    own = canonicalize_name(project.get("name", ""))
    extras = ("", *project.get("optional-dependencies", {}))
    bounds: dict[NormalizedName, SpecifierSet] = {}
    for line in declared_requirements(pyproject):
        requirement = _applicable(line, extras)
        if requirement is None:
            continue
        name = canonicalize_name(requirement.name)
        # A group that installs the project's own extras names the project; it
        # is built from the working tree, so there is no release to compare.
        if name == own:
            continue
        bounds[name] = bounds.get(name, SpecifierSet()) & requirement.specifier
    uv = pyproject.get("tool", {}).get("uv", {})
    overrides: dict[NormalizedName, SpecifierSet] = {}
    # Overrides first and constraints after, as uv applies them: an override
    # replaces the requirement, and a constraint still binds what replaced it.
    # Several override lines for one name are all applied, so they intersect.
    for line in uv.get("override-dependencies", []):
        requirement = _applicable(line, extras)
        if requirement is not None and canonicalize_name(requirement.name) in bounds:
            name = canonicalize_name(requirement.name)
            overrides[name] = overrides.get(name, SpecifierSet()) & requirement.specifier
    bounds.update(overrides)
    for line in uv.get("constraint-dependencies", []):
        requirement = _applicable(line, extras)
        if requirement is not None and canonicalize_name(requirement.name) in bounds:
            bounds[canonicalize_name(requirement.name)] &= requirement.specifier
    return bounds


def _applicable(line: str, extras: Iterable[str]) -> Requirement | None:
    """The requirement, or ``None`` when its marker excludes this install.

    A marker can name an extra (``; extra == 'postgres'``) as well as a table
    can, and ``--all-extras`` installs it, so it applies when it holds with no
    extra or with any extra the project declares. ``extra`` is always supplied,
    since older ``packaging`` raises on a marker that names it otherwise.
    """
    try:
        requirement = Requirement(line)
    except InvalidRequirement as error:
        raise CannotCheck(f"cannot parse requirement {line!r}: {error}") from error
    marker = requirement.marker
    if marker is not None and not any(marker.evaluate({"extra": extra}) for extra in extras):
        return None
    return requirement


def _version_of(filename: str) -> Version | None:
    try:
        if filename.endswith(".whl"):
            return parse_wheel_filename(filename)[1]
        if filename.endswith((".tar.gz", ".zip")):
            return parse_sdist_filename(filename)[1]
    except (InvalidWheelFilename, InvalidSdistFilename, InvalidVersion):
        pass
    # Eggs, installers and legacy names with no parseable version. Nothing
    # current publishes them, and uv does not install them either.
    return None


def _admits(requires_python: str | None, python: Version) -> bool:
    if not requires_python:
        return True
    try:
        return SpecifierSet(requires_python).contains(python, prereleases=True)
    except InvalidSpecifier:
        # Only ancient files carry one, and the resolver refuses them too.
        return False


def _published(raw: str | None) -> datetime.datetime:
    if raw is None:
        # PEP 700 times are served for every file PyPI holds; a mirror that
        # omits them is treated as old, which can only make a hold *more*
        # visible, never hide one.
        return datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    # ``fromisoformat`` accepts the trailing ``Z`` only from Python 3.11.
    return datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))


def releases_from_index(files: Iterable[dict[str, Any]], python: Version) -> list[Release]:
    """Group a simple-API file list into releases this interpreter can install.

    A release counts from its **earliest** installable file: that is when a
    resolver could first have picked it.
    """
    earliest: dict[Version, datetime.datetime] = {}
    for file in files:
        # ``yanked`` is either ``false`` or the reason string.
        if file.get("yanked"):
            continue
        if not _admits(file.get("requires-python"), python):
            continue
        version = _version_of(file["filename"])
        if version is None:
            continue
        published = _published(file.get("upload-time"))
        if version not in earliest or published < earliest[version]:
            earliest[version] = published
    return [Release(version, published) for version, published in earliest.items()]


def _version(release: Release) -> Version:
    # A named key rather than a lambda: with ``default=None`` a type checker
    # widens a lambda's parameter to ``Release | None``.
    return release.version


def classify(
    name: NormalizedName,
    installed: Version,
    releases: Iterable[Release],
    declared: SpecifierSet,
    now: datetime.datetime,
    min_age: datetime.timedelta,
) -> Finding:
    """Compare what was installed with what the declared window admits."""
    allowed = [
        release
        for release in releases
        # ``prereleases=False`` drops pre- and dev releases even where the
        # declared specifier names one (``>=1.0rc1``). Left at its default, a
        # specifier like that would switch them back on, and the job would
        # start failing on a beta nobody here asked for.
        if declared.contains(release.version, prereleases=False)
    ]
    settled = [release for release in allowed if now - release.published >= min_age]
    return Finding(
        name=name,
        installed=installed,
        newest=max(allowed, key=_version, default=None),
        settled=max(settled, key=_version, default=None),
    )


def requested_extras(pyproject: dict[str, Any]) -> dict[NormalizedName, set[str]]:
    """The extras the drift job installs of each direct dependency, from every line naming it."""
    extras = ("", *pyproject.get("project", {}).get("optional-dependencies", {}))
    requested: dict[NormalizedName, set[str]] = {}
    for line in declared_requirements(pyproject):
        requirement = _applicable(line, extras)
        if requirement is not None:
            name = canonicalize_name(requirement.name)
            requested.setdefault(name, set()).update(requirement.extras)
    return requested


def upstream_caps(
    name: NormalizedName,
    version: Version,
    requested: dict[NormalizedName, set[str]],
) -> list[tuple[str, SpecifierSet]]:
    """Requirements of installed direct dependencies on ``name`` that exclude ``version``.

    Only a direct dependency's installed release, read with the extras this
    project asks of it: that is a ceiling upstream wrote down on purpose, and
    upstream is where it is lifted. It does not reach the case this check was
    written for, where the *newer* release of a dependency conflicts with what
    the project declares, and so holds that dependency itself back: no
    installed release excludes the newer one there, so it still fails.
    """
    caps: list[tuple[str, SpecifierSet]] = []
    for holder, extras in sorted(requested.items()):
        if holder == name:
            continue
        try:
            distribution = importlib.metadata.distribution(holder)
        except importlib.metadata.PackageNotFoundError:
            continue
        for line in distribution.requires or []:
            try:
                requirement = Requirement(line)
            except InvalidRequirement:
                # Not ours to parse; skipping it can only leave a hold failing.
                continue
            if canonicalize_name(requirement.name) != name:
                continue
            marker = requirement.marker
            if marker is not None and not any(
                marker.evaluate({"extra": extra}) for extra in ("", *sorted(extras))
            ):
                continue
            if not requirement.specifier.contains(version, prereleases=True):
                label = f"{distribution.metadata['Name']} {distribution.version}: {line}"
                caps.append((label, requirement.specifier))
    return caps


def fetch_files(name: NormalizedName) -> list[dict[str, Any]]:
    request = urllib.request.Request(f"{INDEX}/{name}/", headers={"Accept": ACCEPT})
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                page = json.load(response)
            if not isinstance(page, dict) or not isinstance(page.get("files"), list):
                raise ValueError("the response is not a simple API project page")
            return page["files"]
        # urllib wraps a failure to send the request in ``URLError``, but not
        # one while reading the answer: a connection dropped mid-response is an
        # ``OSError`` or an ``http.client.HTTPException``, and a proxy's HTML
        # page served as a 200 is a ``ValueError``. Each is a failure to look.
        except (OSError, http.client.HTTPException, ValueError) as error:
            # The resolve this runs after has just read the same index, so a
            # failure here is transient. It is retried and then fatal: a check
            # that passes when it could not look is the failure it exists for.
            attempt += 1
            if attempt == 3:
                raise CannotCheck(f"cannot read {INDEX}/{name}/: {error}") from error
            time.sleep(2 ** (attempt - 1))


def _installed(name: NormalizedName) -> Version | None:
    try:
        distribution = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        return None
    # A path, URL or VCS install (PEP 610) has no index release to fall behind.
    if distribution.read_text("direct_url.json") is not None:
        return None
    return Version(distribution.version)


def ask_the_resolver(root: pathlib.Path, name: str, version: Version) -> str:
    """Re-lock with the newer release required, and return what uv says about it.

    ``==`` rather than ``>=``: the question is why *this* release cannot be
    reached, and a range makes uv walk every newer one too, which multiplies the
    derivation without adding a reason.
    """
    command = ["uv", "lock", "--dry-run", "--upgrade-package", f"{name}=={version}"]
    result = subprocess.run(
        command,
        cwd=root,
        capture_output=True,
        text=True,
        env={**os.environ, "NO_COLOR": "1"},
        check=False,
    )
    output = "\n".join(part.strip() for part in (result.stderr, result.stdout) if part.strip())
    if result.returncode == 0:
        # Nothing excludes it, so the resolver preferred something else, and
        # what the dry run would move down is what it was preferred to.
        return (
            f"`{' '.join(command)}` succeeds, so no requirement excludes it and the "
            f"resolver preferred another package's newer release. Requiring it would "
            f"change:\n\n{output}"
        )
    return output


def _age(now: datetime.datetime, published: datetime.datetime) -> str:
    days = (now - published).days
    return f"{published:%Y-%m-%d} ({days} day{'' if days == 1 else 's'} ago)"


def _annotation(level: str, title: str, message: str) -> str:
    # Escaped as the runner documents. A workflow command ends at a newline, so
    # an unescaped message is cut at its first line; and a property value ends
    # at a comma, so an unescaped title is cut there and the rest misread as
    # another property.
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    title = title.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    title = title.replace(":", "%3A").replace(",", "%2C")
    return f"::{level} title={title}::{message}"


def report(
    findings: list[Finding],
    reasons: dict[NormalizedName, str],
    python: Version,
    min_age_days: int,
    now: datetime.datetime,
) -> str:
    held = [finding for finding in findings if finding.failing]
    capped = [finding for finding in findings if finding.held and finding.caps]
    fresh = [finding for finding in findings if finding.fresh]
    lines = [
        f"Checked {len(findings)} direct "
        f"{'dependency' if len(findings) == 1 else 'dependencies'} against PyPI on Python {python}.",
        "",
    ]
    if held:
        lines += [
            "### Held back",
            "",
            "The unpinned resolve installed an older release than `pyproject.toml` allows,",
            "because a requirement elsewhere excludes the newer one. The suite passing says",
            "nothing about the newer release. Remove the conflict, or declare the ceiling",
            "with a comment saying why: a declared ceiling is what this check honours, and",
            "`[tool.uv] constraint-dependencies` declares one without publishing it.",
            "",
            f"| Package | Resolved | Newest allowed past the {min_age_days}-day window "
            "| Newest allowed |",
            "| --- | --- | --- | --- |",
        ]
        for finding in held:
            assert finding.settled is not None and finding.newest is not None
            lines.append(
                f"| `{finding.name}` | {finding.installed} | {finding.settled.version}, "
                f"{_age(now, finding.settled.published)} | {finding.newest.version} |"
            )
        lines.append("")
        for finding in held:
            assert finding.settled is not None
            lines += [
                f"<details><summary>Why <code>{finding.name}</code> stops at "
                f"{finding.installed}</summary>",
                "",
                "```text",
                reasons[finding.name],
                "```",
                "",
                "</details>",
                "",
            ]
    if fresh:
        lines += [
            f"### Newer, but inside the {min_age_days}-day window",
            "",
            "Not a failure: the index may not have propagated it yet. Reported again",
            "on the next run if it is still not resolved.",
            "",
        ]
        for finding in fresh:
            assert finding.newest is not None
            lines.append(
                f"- `{finding.name}` {finding.installed}: {finding.newest.version} published "
                f"{_age(now, finding.newest.published)}"
            )
        lines.append("")
    if capped:
        lines += [
            "### Capped upstream",
            "",
            "Not a failure: a direct dependency's installed release declares a ceiling",
            "that excludes the newer release, and nothing below that ceiling is missed.",
            "That ceiling is upstream's to lift; when it goes, this becomes a hold.",
            "",
        ]
        for finding in capped:
            assert finding.settled is not None
            lines.append(
                f"- `{finding.name}` {finding.installed}: {finding.settled.version} excluded by "
                + "; ".join(f"`{cap}`" for cap in finding.caps)
            )
        lines.append("")
    if not held and not fresh and not capped:
        lines.append("Every direct dependency resolved to its newest allowed release.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument("--min-age-days", type=int, default=7)
    parser.add_argument("--report", type=pathlib.Path, help="also write the report here")
    parser.add_argument(
        "--no-explain",
        action="store_true",
        help="skip asking the resolver why each hold happens",
    )
    args = parser.parse_args(argv)
    try:
        return _check(args)
    except CannotCheck as error:
        print(_annotation("error", "held-back-check cannot run", str(error)))
        return 2


def _check(args: argparse.Namespace) -> int:
    manifest = args.project / "pyproject.toml"
    if not manifest.is_file():
        raise CannotCheck(f"no pyproject.toml in {args.project.resolve()}")
    pyproject = tomllib.loads(manifest.read_text())
    python = Version(platform.python_version())
    now = datetime.datetime.now(datetime.timezone.utc)
    min_age = datetime.timedelta(days=args.min_age_days)

    requested = requested_extras(pyproject)
    findings: list[Finding] = []
    for name, declared in sorted(declared_bounds(pyproject).items()):
        installed = _installed(name)
        if installed is None:
            continue
        releases = releases_from_index(fetch_files(name), python)
        finding = classify(name, installed, releases, declared, now, min_age)
        if finding.held:
            assert finding.settled is not None
            caps = upstream_caps(name, finding.settled.version, requested)
            bound = declared
            for _, specifier in caps:
                bound &= specifier
            # Accepted only when the ceiling explains all of it: a release below
            # it that still did not resolve is a hold of its own.
            if caps and not classify(name, installed, releases, bound, now, min_age).held:
                finding = replace(finding, caps=tuple(label for label, _ in caps))
        findings.append(finding)
    if not findings:
        # Nothing declared is installed, so this is not running in the synced
        # environment, and passing would be a check that did not look.
        raise CannotCheck(
            f"none of the direct dependencies is installed for {sys.executable}; "
            "run this inside the synced environment"
        )

    reasons: dict[NormalizedName, str] = {}
    for finding in findings:
        if finding.held and finding.caps:
            assert finding.settled is not None
            print(
                _annotation(
                    "notice",
                    f"Capped upstream: {finding.name}",
                    f"{finding.name} resolved to {finding.installed}; "
                    f"{finding.settled.version} is excluded by " + "; ".join(finding.caps),
                )
            )
        elif finding.held:
            assert finding.settled is not None
            reasons[finding.name] = (
                "(not asked: --no-explain)"
                if args.no_explain
                else ask_the_resolver(args.project, finding.name, finding.settled.version)
            )
            print(
                _annotation(
                    "error",
                    f"Held back: {finding.name}",
                    f"{finding.name} resolved to {finding.installed}; pyproject.toml allows "
                    f"{finding.settled.version}, published "
                    f"{_age(now, finding.settled.published)}.\n\n"
                    f"{reasons[finding.name]}",
                )
            )
        elif finding.fresh:
            assert finding.newest is not None
            print(
                _annotation(
                    "notice",
                    f"Newer, inside the window: {finding.name}",
                    f"{finding.name} resolved to {finding.installed}; "
                    f"{finding.newest.version} was published "
                    f"{_age(now, finding.newest.published)}.",
                )
            )

    text = report(findings, reasons, python, args.min_age_days, now)
    print(text)
    if args.report is not None:
        # A directory that does not exist yet is created rather than failing
        # the step after the report was already printed.
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as handle:
            handle.write(text + "\n")
    return 1 if any(finding.failing for finding in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
