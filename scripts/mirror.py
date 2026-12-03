#!/usr/bin/env python3
"""Mirror official installer builds to GitHub Releases.

The upstream vendor publishes ``*_latest`` download endpoints that redirect to
versioned files on a CDN; the version lives in the redirect target, so the
mirror resolves each redirect to learn the current version, then archives the
unmodified installer plus a SHA-256 checksum as one GitHub Release per build.
Historical builds stay hosted under the same path layout, so ``--backfill``
walks the version counter downwards to archive them too.

The upstream hosts, endpoint paths and version patterns are NOT baked into this
repository. They are supplied at run time as JSON through the
``VMPAL_MIRROR_CONFIG`` environment variable (a GitHub Actions secret in CI) or
a ``--config`` file. Every URL the script touches is still validated against
the configured host and path layout so a hijacked redirect cannot make it
download from an unexpected place. See the private research repo for the config
schema and the actual values.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

USER_AGENT = "vmpal-release-mirror/1.0"
CONFIG_ENV = "VMPAL_MIRROR_CONFIG"
MAX_ASSET_BYTES = 4_000_000_000  # installers are ~70-130 MB; generous ceiling


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return the 3xx response instead of following it."""

    def redirect_request(self, *args, **kwargs):  # noqa: D401, ANN002, ANN003
        return None


_OPENER = urllib.request.build_opener(NoRedirect)


@dataclass(frozen=True)
class Platform:
    key: str                 # tag prefix / CDN path segment, e.g. "macos"
    label: str               # human label, e.g. "macOS"
    latest_path: str         # path of the redirecting "latest" endpoint on the latest host
    version_re: str          # full-match regex for the version path segment
    assets: tuple[str, ...]  # file basename(s) that live under the version dir
    rank: int                # publish order within a run: higher publishes LAST
    pad: int                 # zero-pad width for the tag's last numeric component

    def tag_version(self, version: str) -> str:
        """Zero-pad the last numeric component so tag strings sort by version.

        GitHub orders releases by ``created_at`` descending, and only falls back
        to the tag name as a STRING (descending) to break ties. Padding (e.g.
        ``0.18`` -> ``0.018``) makes that lexical tiebreak match numeric order,
        so same-timestamp releases still read newest-version-first. (``created_at``
        itself = the committer date of the commit the tag points to at the moment
        the tag association is resolved.)
        """
        parts = version.split(".")
        parts[-1] = parts[-1].zfill(self.pad)
        return ".".join(parts)


@dataclass(frozen=True)
class Config:
    latest_host: str
    files_host: str
    primary_key: str
    platforms: tuple[Platform, ...]

    @property
    def by_key(self) -> dict[str, Platform]:
        return {platform.key: platform for platform in self.platforms}

    def latest_url(self, platform: Platform) -> str:
        return f"https://{self.latest_host}{platform.latest_path}"

    def file_url(self, platform: Platform, version: str, name: str) -> str:
        return f"https://{self.files_host}/{platform.key}/{version}/{name}"


def load_config(source: dict) -> Config:
    """Build a Config from a parsed JSON mapping, validating required fields."""
    try:
        platforms = tuple(
            Platform(
                key=str(p["key"]),
                label=str(p["label"]),
                latest_path=str(p["latest_path"]),
                version_re=str(p["version_re"]),
                assets=tuple(str(a) for a in p["assets"]),
                rank=int(p["rank"]),
                pad=int(p["pad"]),
            )
            for p in source["platforms"]
        )
        config = Config(
            latest_host=str(source["latest_host"]),
            files_host=str(source["files_host"]),
            primary_key=str(source["primary_key"]),
            platforms=platforms,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid mirror config: {exc}") from exc
    if not config.platforms:
        raise ValueError("Mirror config has no platforms")
    for platform in config.platforms:
        re.compile(platform.version_re)  # fail fast on a bad pattern
    return config


def load_config_from_env(config_path: str | None) -> Config:
    """Load config from a --config file, else the VMPAL_MIRROR_CONFIG env var."""
    if config_path:
        text = Path(config_path).read_text(encoding="utf-8")
    else:
        text = os.environ.get(CONFIG_ENV, "").strip()
        if not text:
            raise ValueError(
                f"No mirror config: set the {CONFIG_ENV} environment variable "
                "(a GitHub Actions secret in CI) or pass --config <file.json>."
            )
    return load_config(json.loads(text))


def version_key(version: str) -> tuple[int, ...]:
    """Numeric sort key for a dotted version string (e.g. '0.127' -> (0, 127))."""
    return tuple(int(part) for part in version.split("."))


@dataclass(frozen=True)
class Build:
    platform: Platform
    version: str

    @property
    def tag(self) -> str:
        return f"{self.platform.key}-v{self.platform.tag_version(self.version)}"

    @property
    def title(self) -> str:
        return f"VMPal {self.version} · {self.platform.label}"

    @property
    def publish_key(self) -> tuple[int, tuple[int, ...]]:
        """Ascending publish order: group by platform rank, then version.

        This only orders the work within a single run. On incremental runs each
        new release is created against master HEAD, so its ``created_at`` is
        ~now and it naturally lands on top of the Releases page (which sorts by
        ``created_at`` descending). A one-time ``--backfill`` that mass-creates
        historical releases needs a separate pass to back-date each release's
        ``created_at`` to its real publish time (see the research repo).
        """
        return (self.platform.rank, version_key(self.version))

    def urls(self, config: Config) -> list[tuple[str, str]]:
        return [(config.file_url(self.platform, self.version, name), name)
                for name in self.platform.assets]


def validate_file_url(config: Config, platform: Platform, url: str, name: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != config.files_host
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Unexpected download URL")
    expected = f"/{platform.key}/"
    if not parsed.path.startswith(expected) or Path(parsed.path).name != name:
        raise ValueError("Download URL does not match the expected layout")
    version = parsed.path[len(expected):].split("/", 1)[0]
    if not re.fullmatch(platform.version_re, version):
        raise ValueError("Download URL carries an unexpected version segment")


def resolve_latest(config: Config, platform: Platform) -> str:
    """Return the current version by reading the `*_latest` redirect target."""
    request = urllib.request.Request(
        config.latest_url(platform), method="HEAD", headers={"User-Agent": USER_AGENT}
    )
    try:
        response = _OPENER.open(request, timeout=30)
        location = response.headers.get("Location", "")
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise
        location = exc.headers.get("Location", "")
    if not location:
        raise ValueError(f"{platform.key}: no redirect from latest endpoint")
    parsed = urllib.parse.urlparse(location)
    if parsed.scheme != "https" or parsed.hostname != config.files_host:
        raise ValueError(f"{platform.key}: latest redirect left the files host")
    prefix = f"/{platform.key}/"
    if not parsed.path.startswith(prefix):
        raise ValueError(f"{platform.key}: unexpected latest redirect path")
    version = parsed.path[len(prefix):].split("/", 1)[0]
    if not re.fullmatch(platform.version_re, version):
        raise ValueError(f"{platform.key}: unexpected version in latest redirect")
    return version


def backfill_versions(platform: Platform, latest: str) -> list[str]:
    """Candidate versions from 1 up to the current one, newest first.

    The version counter is the last numeric component; the leading components
    (e.g. ``0.`` for macOS, ``0.1.`` for Windows) are kept fixed at whatever the
    current build uses. Probing is left to the caller so missing builds are
    skipped cheaply.
    """
    head, _, tail = latest.rpartition(".")
    counter = int(tail)
    prefix = f"{head}." if head else ""
    return [f"{prefix}{n}" for n in range(counter, 0, -1)]


def url_exists(url: str) -> bool:
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        _OPENER.open(request, timeout=30).read()
        return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def discover(config: Config, platforms: list[Platform], backfill: bool) -> tuple[list[Build], dict[str, str]]:
    latest_versions: dict[str, str] = {}
    builds: list[Build] = []
    for platform in platforms:
        latest = resolve_latest(config, platform)
        latest_versions[platform.key] = latest
        if not backfill:
            builds.append(Build(platform, latest))
            continue
        for version in backfill_versions(platform, latest):
            if version == latest or url_exists(config.file_url(platform, version, platform.assets[0])):
                builds.append(Build(platform, version))
    return builds, latest_versions


def list_releases(repo: str) -> list[dict]:
    releases: list[dict] = []
    page = 1
    while True:
        result = subprocess.check_output(
            ["gh", "api", f"repos/{repo}/releases?per_page=100&page={page}"], text=True
        )
        batch = json.loads(result)
        releases.extend(batch)
        if len(batch) < 100:
            return releases
        page += 1


def release_is_incomplete(repo: str, config: Config, build: Build) -> bool:
    expected = {name for _, name in build.urls(config)} | {"SHA256SUMS.txt"}
    result = subprocess.check_output(
        ["gh", "api", f"repos/{repo}/releases/tags/{urllib.parse.quote(build.tag, safe='')}",
         "--jq", '[.assets[] | select(.state == "uploaded") | .name]'],
        text=True,
    )
    return not expected.issubset(set(json.loads(result)))


def download(config: Config, platform: Platform, url: str, name: str, destination: Path) -> str:
    validate_file_url(config, platform, url, name)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    size = 0
    with _OPENER.open(request, timeout=120) as response:
        final = response.geturl()
        if final != url:
            validate_file_url(config, platform, final, name)
        with destination.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ASSET_BYTES:
                    raise ValueError(f"{name} exceeds {MAX_ASSET_BYTES} bytes")
                output.write(chunk)
                digest.update(chunk)
    if size == 0:
        raise ValueError(f"{name} is empty")
    return digest.hexdigest()


def publish(repo: str, config: Config, build: Build, latest_versions: dict[str, str], repair: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="vmpal-release-") as temporary:
        directory = Path(temporary)
        assets: list[Path] = []
        lines: list[str] = []
        for url, name in build.urls(config):
            asset = directory / name
            checksum = download(config, build.platform, url, name, asset)
            assets.append(asset)
            lines.append(f"{checksum}  {name}")
        checksums = directory / "SHA256SUMS.txt"
        checksums.write_text("\n".join(lines) + "\n", encoding="utf-8")
        notes = directory / "RELEASE_NOTES.md"
        body = (
            f"Official, unmodified VMPal {build.version} for {build.platform.label}.\n\n"
            "Mirrored byte-for-byte for version archival / offline use.\n\n"
            "**SHA-256**\n```\n" + "\n".join(lines) + "\n```\n"
        )
        notes.write_text(body, encoding="utf-8")
        if repair:
            command = ["gh", "release", "upload", build.tag, *(str(a) for a in assets),
                       str(checksums), "--repo", repo, "--clobber"]
        else:
            is_latest = build.version == latest_versions.get(build.platform.key) and \
                build.platform.key == config.primary_key
            command = [
                "gh", "release", "create", build.tag,
                "--repo", repo,
                "--title", build.title,
                "--notes-file", str(notes),
                "--latest" if is_latest else "--latest=false",
                *(str(a) for a in assets), str(checksums),
            ]
        subprocess.run(command, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", default="all",
                        help="platform key from the config, or 'all'")
    parser.add_argument("--config", help="path to a JSON config file (overrides "
                        f"the {CONFIG_ENV} environment variable)")
    parser.add_argument("--backfill", action="store_true")
    parser.add_argument("--max-per-run", type=int, default=16)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.max_per_run <= 128:
        parser.error("--max-per-run must be between 1 and 128")

    try:
        config = load_config_from_env(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1

    by_key = config.by_key
    if args.platform != "all" and args.platform not in by_key:
        parser.error(f"--platform must be 'all' or one of {sorted(by_key)}")

    repo = os.environ.get("GITHUB_REPOSITORY", "LOVECHEN/vmpal-release")
    selected = list(config.platforms) if args.platform == "all" else [by_key[args.platform]]

    try:
        candidates, latest_versions = discover(config, selected, args.backfill)
        releases = [] if args.dry_run else list_releases(repo)
        mirrored = {release["tag_name"] for release in releases}
    except Exception as exc:  # noqa: BLE001
        print(f"Discovery failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    pending = sorted(
        (build for build in candidates
         if build.tag not in mirrored or release_is_incomplete(repo, config, build)),
        key=lambda build: build.publish_key,
    )
    print(f"Discovered {len(candidates)} builds; {len(pending)} not mirrored", flush=True)
    if args.dry_run:
        for build in pending[:args.max_per_run]:
            print(f"{build.tag}  ({build.title})")
        return 0

    failures = 0
    published = 0
    for build in pending:
        if published >= args.max_per_run:
            break
        try:
            publish(repo, config, build, latest_versions, repair=build.tag in mirrored)
            published += 1
            print(f"Published {build.tag} ({published}/{args.max_per_run})", flush=True)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"Failed {build.tag}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    print(f"Published {published}; remaining {len(pending) - published}; failures {failures}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
