#!/usr/bin/env python3
"""Describe what changed between the old and new digest of each pinned image in a diff.

Dependabot's digest-only bumps (`image:tag@sha256:old` -> `@sha256:new`) come with no changelog: the
PR body says "Updates chainguard/python from b00f13b to 4ce2a81" and nothing else. This script reads
the unified diff of the PR, pairs each removed `<image>@sha256:<digest>` line with the added line for
the same image, pulls both images' manifests anonymously from their registry, reads the OS package
database out of the layers (apk for Wolfi/Chainguard/Alpine, dpkg for Debian and distroless) and
the Python packages installed with pip (`*.dist-info/METADATA` and `*.egg-info/PKG-INFO` anywhere in
the image), and writes a Markdown report: packages changed, added and removed, and changes to the image config
(entrypoint, user, env, labels).

Only the Python standard library is used. Layers compressed with zstd need the `zstd` CLI.

With --grype-dir, the report also compares Grype scans of the old and new image (JSON written by
`grype registry:<ref> -o json` into <dir>/<digest hex>.json; --list-scan-refs lists what to scan):
vulnerability counts per severity, and the findings this bump fixes and introduces.

Pulls are anonymous, except for the registry named in REGISTRY_AUTH_HOST (default ghcr.io) when
REGISTRY_TOKEN is set: then the token is sent as the password for the pull token, which reads private
packages (on GitHub Actions: the job's GITHUB_TOKEN with `packages: read`).

Usage:
    gh pr diff 123 | image_digest_diff.py --out report.md
    image_digest_diff.py --pair cgr.dev/chainguard/python:latest@sha256:aaa...  cgr.dev/...@sha256:bbb...
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

PLATFORM_OS = "linux"
USER_AGENT = "image-digest-diff/1"

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)

# Package databases, as paths inside the image without the leading slash.
APK_DBS = ("lib/apk/db/installed", "usr/lib/apk/db/installed")
DPKG_STATUS = "var/lib/dpkg/status"
DPKG_STATUS_D = "var/lib/dpkg/status.d/"  # distroless: one file per package
# Python distributions, wherever their site-packages is (system, venv, --target directory).
PY_METADATA_RE = re.compile(r"[^/]+\.(?:dist-info/METADATA|egg-info/PKG-INFO)$")
PY_HEADER_BYTES = 16384  # Name and Version are in the header, before the long description

# `image@sha256:<hex>` with an optional tag; the image part may carry a registry host and port.
REF_RE = re.compile(
    r"(?P<image>[a-z0-9][a-z0-9._\-/:]*?[a-z0-9])(?::(?P<tag>[\w][\w.\-]{0,127}))?@(?P<digest>sha256:[0-9a-f]{64})"
)


# --------------------------------------------------------------------------------------------- refs


@dataclass(frozen=True)
class ImageRef:
    registry: str  # host used for the API, e.g. registry-1.docker.io
    repository: str  # e.g. library/debian
    tag: str | None
    digest: str
    display: str  # the image name as written, without tag and digest

    @property
    def key(self) -> str:
        return f"{self.registry}/{self.repository}"

    def __str__(self) -> str:
        tag = f":{self.tag}" if self.tag else ""
        return f"{self.display}{tag}@{self.digest}"


def parse_ref(image: str, tag: str | None, digest: str) -> ImageRef:
    first, _, rest = image.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, repository = first, rest
    else:
        registry, repository = "docker.io", image
    if registry == "docker.io":
        registry = "registry-1.docker.io"
        if "/" not in repository:
            repository = f"library/{repository}"
    return ImageRef(registry, repository, tag, digest, image)


def parse_ref_string(text: str) -> ImageRef:
    m = REF_RE.fullmatch(text.strip())
    if not m:
        raise SystemExit(f"not an image@sha256 reference: {text}")
    return parse_ref(m["image"], m["tag"], m["digest"])


@dataclass
class Bump:
    old: ImageRef
    new: ImageRef
    files: set[str] = field(default_factory=set)


def bumps_from_diff(diff: str) -> list[Bump]:
    """Pair each removed image@digest with the added one for the same repository, per file."""
    removed: dict[tuple[str, str], list[ImageRef]] = {}
    added: dict[tuple[str, str], list[ImageRef]] = {}
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            path = target[2:] if target.startswith("b/") else target
            continue
        if line.startswith("--- ") or line[:1] not in ("+", "-"):
            continue
        side = removed if line[0] == "-" else added
        for m in REF_RE.finditer(line[1:]):
            ref = parse_ref(m["image"], m["tag"], m["digest"])
            side.setdefault((path, ref.key), []).append(ref)

    bumps: dict[tuple[str, str, str], Bump] = {}
    for (path, key), olds in removed.items():
        for old, new in zip(olds, added.get((path, key), [])):
            if old.digest == new.digest:
                continue
            pair = (key, old.digest, new.digest)
            bump = bumps.setdefault(pair, Bump(old, new))
            bump.files.add(path)
    return list(bumps.values())


# ----------------------------------------------------------------------------------------- registry


class _DropAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """Blob downloads redirect to object storage with a signed URL, which rejects (HTTP 400) a request
    that still carries the registry's bearer token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


_OPENER = urllib.request.build_opener(_DropAuthOnRedirect)


class Registry:
    """Anonymous pull client for the OCI distribution API."""

    def __init__(self, platform_arch: str, cache: Path):
        self.arch = platform_arch
        self.cache = cache
        self.tokens: dict[tuple[str, str], str] = {}

    def _request(self, ref: ImageRef, path: str, accept: str | None = None):
        url = f"https://{ref.registry}/v2/{ref.repository}/{path}"
        headers = {"User-Agent": USER_AGENT}
        if accept:
            headers["Accept"] = accept
        token = self.tokens.get((ref.registry, ref.repository))
        for attempt in range(2):
            if token:
                headers["Authorization"] = f"Bearer {token}"
            try:
                return _OPENER.open(urllib.request.Request(url, headers=headers), timeout=120)
            except urllib.error.HTTPError as err:
                if err.code != 401 or attempt:
                    raise
                token = self._token(ref, err.headers.get("WWW-Authenticate", ""))
        raise AssertionError("unreachable")

    def _token(self, ref: ImageRef, challenge: str) -> str:
        if not challenge.lower().startswith("bearer "):
            raise RuntimeError(f"{ref.registry}: unsupported auth challenge {challenge!r}")
        params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        query = {"scope": f"repository:{ref.repository}:pull"}
        if "service" in params:
            query["service"] = params["service"]
        url = f"{params['realm']}?{urllib.parse.urlencode(query)}"
        headers = {"User-Agent": USER_AGENT}
        secret = os.environ.get("REGISTRY_TOKEN", "")
        if secret and ref.registry == os.environ.get("REGISTRY_AUTH_HOST", "ghcr.io"):
            basic = base64.b64encode(f"token:{secret}".encode()).decode()
            headers["Authorization"] = f"Basic {basic}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.load(resp)
        token = body.get("token") or body.get("access_token")
        self.tokens[(ref.registry, ref.repository)] = token
        return token

    def manifest(self, ref: ImageRef) -> tuple[dict, str]:
        """The image manifest for this platform, and its digest (differs from ref's for an index)."""
        digest = ref.digest
        with self._request(ref, f"manifests/{digest}", MANIFEST_ACCEPT) as resp:
            doc = json.load(resp)
        if "manifests" in doc:
            matches = [
                m
                for m in doc["manifests"]
                if m.get("platform", {}).get("os") == PLATFORM_OS
                and m.get("platform", {}).get("architecture") == self.arch
            ]
            if not matches:
                raise RuntimeError(f"{ref}: no {PLATFORM_OS}/{self.arch} entry in the index")
            digest = matches[0]["digest"]
            with self._request(ref, f"manifests/{digest}", MANIFEST_ACCEPT) as resp:
                doc = json.load(resp)
        return doc, digest

    def blob(self, ref: ImageRef, digest: str) -> Path:
        """Download a blob into the cache (shared layers are fetched once) and verify its digest."""
        path = self.cache / digest.replace(":", "_")
        if path.exists():
            return path
        sha = hashlib.sha256()
        tmp = path.with_suffix(".part")
        with self._request(ref, f"blobs/{digest}") as resp, open(tmp, "wb") as out:
            while chunk := resp.read(1 << 20):
                sha.update(chunk)
                out.write(chunk)
        if f"sha256:{sha.hexdigest()}" != digest:
            tmp.unlink()
            raise RuntimeError(f"{ref}: blob {digest} failed digest verification")
        tmp.rename(path)
        return path


# ----------------------------------------------------------------------------------------- packages


@dataclass
class Image:
    ref: ImageRef
    manifest_digest: str
    config: dict
    packages: dict[str, str]  # name -> version
    package_db: str  # apk, dpkg or none
    size: int
    python: dict[str, str] = field(default_factory=dict)  # normalized name -> version(s)


def open_layer(path: Path, media_type: str) -> tarfile.TarFile:
    if "zstd" in media_type:
        if not shutil.which("zstd"):
            raise RuntimeError("layer is zstd-compressed and the zstd CLI is not installed")
        raw = subprocess.run(["zstd", "-dc", str(path)], check=True, capture_output=True).stdout
        return tarfile.open(fileobj=io.BytesIO(raw), mode="r:")
    with open(path, "rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b":
        return tarfile.open(fileobj=gzip.open(path), mode="r|")
    return tarfile.open(path, mode="r|")


def read_package_files(registry: Registry, ref: ImageRef, manifest: dict) -> dict[str, bytes]:
    """The package database files as the merged filesystem has them (later layers win)."""
    files: dict[str, bytes] = {}
    for layer in manifest["layers"]:
        path = registry.blob(ref, layer["digest"])
        with open_layer(path, layer.get("mediaType", "")) as tar:
            for member in tar:
                name = member.name.lstrip("./")
                base = name.rsplit("/", 1)[-1]
                parent = name[: -len(base)]
                if base == ".wh..wh..opq":
                    for key in [k for k in files if k.startswith(parent)]:
                        del files[key]
                    continue
                if base.startswith(".wh."):
                    gone = parent + base[4:]
                    for key in [k for k in files if k == gone or k.startswith(gone + "/")]:
                        del files[key]
                    continue
                if not member.isfile():
                    continue
                if name in APK_DBS or name == DPKG_STATUS or name.startswith(DPKG_STATUS_D):
                    files[name] = tar.extractfile(member).read()
                elif PY_METADATA_RE.search(name):
                    files[name] = tar.extractfile(member).read(PY_HEADER_BYTES)
    return files


def parse_apk(text: str) -> dict[str, str]:
    packages: dict[str, str] = {}
    name = version = None
    for line in text.splitlines() + [""]:
        if not line:
            if name:
                packages[name] = version or "?"
            name = version = None
        elif line.startswith("P:"):
            name = line[2:]
        elif line.startswith("V:"):
            version = line[2:]
    return packages


def normalize_python_name(name: str) -> str:
    """PEP 503 form, so `Foo_Bar` and `foo-bar` are one package."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_python_metadata(text: str) -> tuple[str, str] | None:
    header = text.replace("\r\n", "\n").split("\n\n", 1)[0]
    name = re.search(r"^Name:\s*(.+?)\s*$", header, flags=re.M)
    version = re.search(r"^Version:\s*(.+?)\s*$", header, flags=re.M)
    if not name or not version:
        return None
    return normalize_python_name(name[1]), version[1]


def parse_dpkg(text: str) -> dict[str, str]:
    packages: dict[str, str] = {}
    for stanza in re.split(r"\n\s*\n", text):
        fields = dict(re.findall(r"^([\w-]+):\s*(.*)$", stanza, flags=re.M))
        if "Package" not in fields:
            continue
        if "Status" in fields and "installed" not in fields["Status"].split():
            continue
        packages[fields["Package"]] = fields.get("Version", "?")
    return packages


MAX_LAYER_BYTES = 2 << 30  # skip reading layers of images larger than this (compressed)


def load_image(registry: Registry, ref: ImageRef) -> Image:
    manifest, digest = registry.manifest(ref)
    config = json.loads(registry.blob(ref, manifest["config"]["digest"]).read_text())
    size = sum(layer.get("size", 0) for layer in manifest["layers"])
    if size > MAX_LAYER_BYTES:
        raise RuntimeError(f"{human_size(size)} compressed, over the {human_size(MAX_LAYER_BYTES)} limit")
    files = read_package_files(registry, ref, manifest)
    packages: dict[str, str] = {}
    db = "none"
    for path in APK_DBS:
        if path in files:
            packages.update(parse_apk(files[path].decode("utf-8", "replace")))
            db = "apk"
    dpkg_texts = [v for k, v in files.items() if k == DPKG_STATUS or k.startswith(DPKG_STATUS_D)]
    if dpkg_texts:
        for text in dpkg_texts:
            packages.update(parse_dpkg(text.decode("utf-8", "replace")))
        db = "dpkg" if db == "none" else f"{db}+dpkg"
    python: dict[str, set[str]] = {}
    for path, data in files.items():
        if PY_METADATA_RE.search(path):
            parsed = parse_python_metadata(data.decode("utf-8", "replace"))
            if parsed:
                python.setdefault(parsed[0], set()).add(parsed[1])
    # One distribution can sit in several site-packages (system and venv) at different versions.
    python_versions = {n: ", ".join(sorted(v)) for n, v in python.items()}
    return Image(ref, digest, config, packages, db, size, python_versions)


# ------------------------------------------------------------------------------------------- report


def short(digest: str) -> str:
    return digest.split(":", 1)[-1][:12]


def md(text: object) -> str:
    return str(text).replace("|", "\\|").replace("`", "'")


def human_size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024 or unit == "GiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return str(n)


def config_changes(old: dict, new: dict) -> list[tuple[str, str, str]]:
    a, b = old.get("config") or {}, new.get("config") or {}
    rows: list[tuple[str, str, str]] = []
    for key in ("Entrypoint", "Cmd", "User", "WorkingDir", "ExposedPorts", "Volumes", "StopSignal"):
        if a.get(key) != b.get(key):
            rows.append((key, json.dumps(a.get(key)), json.dumps(b.get(key))))
    env_a = dict(e.split("=", 1) for e in a.get("Env") or [] if "=" in e)
    env_b = dict(e.split("=", 1) for e in b.get("Env") or [] if "=" in e)
    for name in sorted(env_a.keys() | env_b.keys()):
        if env_a.get(name) != env_b.get(name):
            rows.append((f"Env {name}", env_a.get(name, "—"), env_b.get(name, "—")))
    lab_a, lab_b = a.get("Labels") or {}, b.get("Labels") or {}
    for name in sorted(lab_a.keys() | lab_b.keys()):
        if lab_a.get(name) != lab_b.get(name):
            rows.append((f"Label {name}", lab_a.get(name, "—"), lab_b.get(name, "—")))
    return rows


SEVERITIES = ("Critical", "High", "Medium", "Low", "Negligible", "Unknown")
MAX_VULN_ROWS = 25


@dataclass(frozen=True)
class Finding:
    vuln: str
    package: str
    version: str
    severity: str
    fixed_in: str
    url: str


def load_grype(path: Path) -> dict[tuple[str, str], Finding] | None:
    """Grype JSON findings keyed by (vulnerability, package); None when the scan is missing."""
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    findings: dict[tuple[str, str], Finding] = {}
    for match in doc.get("matches") or []:
        vuln = match.get("vulnerability") or {}
        art = match.get("artifact") or {}
        severity = vuln.get("severity") or "Unknown"
        if severity not in SEVERITIES:
            severity = "Unknown"
        fix = vuln.get("fix") or {}
        fixed_in = ", ".join(fix.get("versions") or []) or ("won't fix" if fix.get("state") == "wont-fix" else "—")
        url = vuln.get("dataSource") or ""
        key = (vuln.get("id", "?"), art.get("name", "?"))
        findings[key] = Finding(key[0], key[1], art.get("version", "?"), severity, fixed_in, url)
    return findings


def severity_counts(findings: dict[tuple[str, str], Finding]) -> dict[str, int]:
    counts = dict.fromkeys(SEVERITIES, 0)
    for f in findings.values():
        counts[f.severity] += 1
    return counts


def vuln_link(f: Finding) -> str:
    return f"[{md(f.vuln)}]({f.url})" if f.url.startswith("https://") else f"`{md(f.vuln)}`"


def finding_rows(findings: list[Finding], header: str, row) -> list[str]:
    order = {s: i for i, s in enumerate(SEVERITIES)}
    findings = sorted(findings, key=lambda f: (order[f.severity], f.package, f.vuln))
    out = [header, "|---|---|---|---|"]
    out += [row(f) for f in findings[:MAX_VULN_ROWS]]
    if len(findings) > MAX_VULN_ROWS:
        out.append(f"| … | {len(findings) - MAX_VULN_ROWS} more | | |")
    return out + [""]


def render_vulns(old: dict | None, new: dict | None) -> list[str]:
    out = ["**Vulnerabilities (Grype)**", ""]
    if old is None or new is None:
        missing = " and ".join(n for n, v in (("old", old), ("new", new)) if v is None)
        return out + [f"_No Grype scan of the {missing} image (see the job log)._", ""]
    a, b = severity_counts(old), severity_counts(new)
    shown = [s for s in SEVERITIES if a[s] or b[s]] or ["Critical", "High"]
    out += ["| | " + " | ".join(shown) + " | Total |", "|---|" + "---|" * (len(shown) + 1)]
    out.append("| Old | " + " | ".join(str(a[s]) for s in shown) + f" | {len(old)} |")
    out.append("| New | " + " | ".join(str(b[s]) for s in shown) + f" | {len(new)} |")
    out.append("")
    fixed = [old[k] for k in old.keys() - new.keys()]
    added = [new[k] for k in new.keys() - old.keys()]
    if not fixed and not added:
        return out + ["No vulnerabilities fixed or introduced by this bump.", ""]
    if fixed:
        out += [f"✅ **Fixed by this bump ({len(fixed)})**", ""]
        out += finding_rows(
            fixed,
            "| Vulnerability | Severity | Package | Was |",
            lambda f: f"| {vuln_link(f)} | {f.severity} | `{md(f.package)}` | {md(f.version)} |",
        )
    if added:
        out += [f"⚠️ **New in this bump ({len(added)})**", ""]
        out += finding_rows(
            added,
            "| Vulnerability | Severity | Package | Fixed in |",
            lambda f: f"| {vuln_link(f)} | {f.severity} | `{md(f.package)} {md(f.version)}` | {md(f.fixed_in)} |",
        )
    return out


def grype_file(grype_dir: Path, ref: ImageRef) -> Path:
    return grype_dir / f"{ref.digest.split(':', 1)[1]}.json"


COLLAPSE_ROWS = 15  # longer package tables go in a <details> block


def package_changes(old: dict[str, str], new: dict[str, str]) -> tuple[list[str], list[str], list[str]]:
    changed = sorted(n for n in old.keys() & new.keys() if old[n] != new[n])
    return changed, sorted(new.keys() - old.keys()), sorted(old.keys() - new.keys())


def package_section(label: str, old: dict[str, str], new: dict[str, str], changes) -> list[str]:
    changed, added, removed = changes
    if not (changed or added or removed):
        return [f"**{label}:** no changes", ""]
    rows = [(n, old[n], new[n]) for n in changed]
    rows += [(n, "—", new[n]) for n in added]
    rows += [(n, old[n], "—") for n in removed]
    counts = f"{len(changed)} changed, {len(added)} added, {len(removed)} removed"
    table = ["| Package | Old | New |", "|---|---|---|"]
    table += [f"| `{md(n)}` | {md(a)} | {md(b)} |" for n, a, b in rows]
    if len(rows) <= COLLAPSE_ROWS:
        return [f"**{label}:** {counts}", "", *table, ""]
    # The blank line after <summary> makes GitHub render the table inside as Markdown.
    return ["<details>", f"<summary><b>{label}:</b> {counts}</summary>", "", *table, "", "</details>", ""]


def render_bump(bump: Bump, old: Image, new: Image, grype_dir: Path | None = None) -> str:
    title = bump.new.display + (f":{bump.new.tag}" if bump.new.tag else "")
    if bump.old.tag and bump.old.tag != bump.new.tag:
        title = f"{bump.old.display}:{bump.old.tag} → {bump.new.tag}"
    out = [f"### `{title}`", ""]
    files = ", ".join(f"`{f}`" for f in sorted(bump.files))
    out.append(f"`{short(bump.old.digest)}` → `{short(bump.new.digest)}` in {files}")
    out.append("")
    out.append("| | Old | New |")
    out.append("|---|---|---|")
    out.append(f"| Created | {md(old.config.get('created', '?'))} | {md(new.config.get('created', '?'))} |")
    out.append(f"| Compressed size ({PLATFORM_OS}/{REGISTRY_ARCH}) | {human_size(old.size)} | {human_size(new.size)} |")
    if old.package_db != "none" or new.package_db != "none":
        out.append(f"| OS packages ({new.package_db}) | {len(old.packages)} | {len(new.packages)} |")
    if old.python or new.python:
        out.append(f"| Python packages | {len(old.python)} | {len(new.python)} |")
    out.append("")

    os_changes = package_changes(old.packages, new.packages)
    py_changes = package_changes(old.python, new.python)
    has_os_db = not (old.package_db == "none" and new.package_db == "none")
    has_python = bool(old.python or new.python)

    if not has_os_db and not has_python:
        out.append("_No apk, dpkg or Python package metadata in either image; only the config is compared._")
        out.append("")
    elif not any(os_changes) and not any(py_changes):
        if bump.old.tag != bump.new.tag:
            out.append(
                f"**No package changes** although the tag moved ({md(bump.old.tag)} → {md(bump.new.tag)}): "
                "the change is outside the package metadata read here (application files, or packages "
                "installed without apk, dpkg or pip)."
            )
        else:
            out.append("**No package changes.** Same packages at the same versions: a rebuild.")
        out.append("")
    else:
        if has_os_db:
            out += package_section(f"OS packages ({new.package_db})", old.packages, new.packages, os_changes)
        if has_python:
            out += package_section("Python packages", old.python, new.python, py_changes)

    cfg = config_changes(old.config, new.config)
    if cfg:
        out.append("**Image config**")
        out.append("")
        out.append("| Field | Old | New |")
        out.append("|---|---|---|")
        out.extend(f"| {md(k)} | `{md(a)}` | `{md(b)}` |" for k, a, b in cfg)
        out.append("")
    if grype_dir is not None:
        out += render_vulns(load_grype(grype_file(grype_dir, bump.old)), load_grype(grype_file(grype_dir, bump.new)))
    return "\n".join(out)


REGISTRY_ARCH = "amd64"


def list_scan_refs(bumps: list[Bump], arch: str, out: Path) -> int:
    """Write the images to scan with Grype, skipping those over the size limit (manifests only)."""
    lines: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as tmp:
        registry = Registry(arch, Path(tmp))
        for bump in bumps:
            for ref in (bump.old, bump.new):
                try:
                    manifest, _ = registry.manifest(ref)
                except Exception as err:
                    print(f"::warning::{ref}: {err}", file=sys.stderr)
                    continue
                size = sum(layer.get("size", 0) for layer in manifest["layers"])
                if size > MAX_LAYER_BYTES:
                    print(f"skipping {ref}: {human_size(size)} compressed", file=sys.stderr)
                    continue
                lines[ref.digest.split(":", 1)[1]] = f"registry:{ref.display}@{ref.digest}"
    out.write_text("".join(f"{k} {v}\n" for k, v in lines.items()))
    return 0


def main() -> int:
    global REGISTRY_ARCH
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--pair", nargs=2, action="append", metavar=("OLD", "NEW"), help="compare two references directly"
    )
    parser.add_argument("--diff", type=Path, help="unified diff to read (default: stdin unless --pair is given)")
    parser.add_argument("--arch", default="amd64", help="platform architecture to compare (default: amd64)")
    parser.add_argument("--out", type=Path, help="write the Markdown report here (default: stdout)")
    parser.add_argument("--cache", type=Path, help="blob cache directory (default: a temporary directory)")
    parser.add_argument("--grype-dir", type=Path, help="add the Grype comparison from <dir>/<digest hex>.json")
    parser.add_argument(
        "--list-scan-refs",
        type=Path,
        help="only write '<digest hex> <grype source>' per image to scan (images under the size limit) and exit",
    )
    args = parser.parse_args()
    REGISTRY_ARCH = args.arch

    if args.pair:
        bumps = [Bump(parse_ref_string(a), parse_ref_string(b), {"(command line)"}) for a, b in args.pair]
    else:
        text = args.diff.read_text() if args.diff else sys.stdin.read()
        bumps = bumps_from_diff(text)

    if args.list_scan_refs:
        return list_scan_refs(bumps, args.arch, args.list_scan_refs)

    sections: list[str] = []
    failed = False
    with tempfile.TemporaryDirectory() as tmp:
        cache = args.cache or Path(tmp)
        cache.mkdir(parents=True, exist_ok=True)
        registry = Registry(args.arch, cache)
        for bump in bumps:
            print(f"comparing {bump.old} -> {bump.new.digest}", file=sys.stderr)
            try:
                old = load_image(registry, bump.old)
                new = load_image(registry, bump.new)
                sections.append(render_bump(bump, old, new, args.grype_dir))
            except Exception as err:  # one unreadable image shouldn't hide the others
                failed = True
                print(f"::warning::{bump.new.display}: {err}", file=sys.stderr)
                pair = f"`{short(bump.old.digest)}` → `{short(bump.new.digest)}`"
                sections.append(f"### `{bump.new.display}`\n\n⚠️ Could not compare {pair}: {md(err)}\n")

    if not bumps:
        report = ""
    else:
        report = "## 🔎 What changed in the pinned images\n\n" + "\n".join(sections)
        report += (
            f"\n<sub>Packages read from each image's apk/dpkg database and Python package metadata "
            f"({PLATFORM_OS}/{args.arch}). Other language packages (npm, Go modules, …) are not listed"
            + ("; Grype scans the whole image, them included." if args.grype_dir else ".")
            + "</sub>\n"
        )
    if args.out:
        args.out.write_text(report)
    else:
        sys.stdout.write(report)
    return 1 if failed and not sections else 0


if __name__ == "__main__":
    sys.exit(main())
