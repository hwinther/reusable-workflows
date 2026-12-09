#!/usr/bin/env bash
# Tests for .github/actions/image-digest-diff/scripts/image_digest_diff.py, offline: diff parsing and
# pairing, the apk and dpkg parsers, layer whiteouts and the report. No registry is contacted.
# Run: bash scripts/image-digest-diff.test.sh (non-zero exit if a case fails).
set -uo pipefail
export LC_ALL=C.UTF-8

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT_DIR="$REPO_ROOT/.github/actions/image-digest-diff/scripts"
WORK="$REPO_ROOT/.test-work/image-digest-diff"
rm -rf "$WORK"
mkdir -p "$WORK"

SCRIPT_DIR="$SCRIPT_DIR" WORK="$WORK" python3 -I - <<'PY'
import importlib.util, io, json, os, sys, tarfile
from pathlib import Path

spec = importlib.util.spec_from_file_location("idd", Path(os.environ["SCRIPT_DIR"]) / "image_digest_diff.py")
idd = importlib.util.module_from_spec(spec)
sys.modules["idd"] = idd
spec.loader.exec_module(idd)
work = Path(os.environ["WORK"])

passed = failed = 0
def ok(name, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"❌ {name}")

A, B, C, D = ("sha256:" + c * 64 for c in "abcd")

# --- refs
r = idd.parse_ref_string(f"debian:trixie-slim@{A}")
ok("docker hub official image", (r.registry, r.repository, r.tag) == ("registry-1.docker.io", "library/debian", "trixie-slim"))
r = idd.parse_ref_string(f"cgr.dev/chainguard/python:latest-dev@{A}")
ok("registry host", (r.registry, r.repository, r.tag) == ("cgr.dev", "chainguard/python", "latest-dev"))
r = idd.parse_ref_string(f"localhost:5000/team/app@{A}")
ok("registry with port, no tag", (r.registry, r.repository, r.tag) == ("localhost:5000", "team/app", None))
r = idd.parse_ref_string(f"grafana/grafana:12.0.1@{A}")
ok("docker hub user image", (r.registry, r.repository) == ("registry-1.docker.io", "grafana/grafana"))

# --- diff pairing
diff = f"""diff --git a/images/x/Dockerfile b/images/x/Dockerfile
--- a/images/x/Dockerfile
+++ b/images/x/Dockerfile
@@ -1,4 +1,4 @@
-FROM cgr.dev/chainguard/python:latest-dev@{A} AS builder
+FROM cgr.dev/chainguard/python:latest-dev@{B} AS builder
-FROM cgr.dev/chainguard/python:latest@{C} AS final
+FROM cgr.dev/chainguard/python:latest@{D} AS final
diff --git a/clusters/app/deploy.yaml b/clusters/app/deploy.yaml
--- a/clusters/app/deploy.yaml
+++ b/clusters/app/deploy.yaml
@@ -1,2 +1,2 @@
-          image: golang:1.27.4-alpine@{A}
+          image: golang:1.27.5-alpine@{B}
-          image: unchanged/image:1@{C}
+          image: unchanged/image:1@{C}
diff --git a/y/Dockerfile b/y/Dockerfile
--- a/y/Dockerfile
+++ b/y/Dockerfile
@@ -1 +1 @@
-FROM removed/only:1@{A}
"""
bumps = idd.bumps_from_diff(diff)
pairs = {(b.old.display, b.old.tag, b.old.digest[7], b.new.tag, b.new.digest[7]) for b in bumps}
ok("two stages of one image pair in order", ("cgr.dev/chainguard/python", "latest-dev", "a", "latest-dev", "b") in pairs and ("cgr.dev/chainguard/python", "latest", "c", "latest", "d") in pairs)
ok("tag change pairs by repository", ("golang", "1.27.4-alpine", "a", "1.27.5-alpine", "b") in pairs)
ok("unchanged digest and lone removal are skipped", len(bumps) == 3)
ok("file recorded", any("images/x/Dockerfile" in b.files for b in bumps))
ok("no digests, no bumps", idd.bumps_from_diff("--- a/x\n+++ b/x\n-foo\n+bar\n") == [])

# --- parsers
apk = "C:Q1abc=\nP:musl\nV:1.2.5-r0\nA:x86_64\n\nP:sqlite-libs\nV:3.55.0-r0\n\n"
ok("apk", idd.parse_apk(apk) == {"musl": "1.2.5-r0", "sqlite-libs": "3.55.0-r0"})
dpkg = """Package: libc6
Status: install ok installed
Architecture: amd64
Version: 2.41-12+deb13u5

Package: gone
Status: deinstall ok config-files
Version: 1.0

Package: tzdata
Architecture: all
Version: 2026a-1
"""
ok("dpkg skips not-installed, keeps distroless (no Status)", idd.parse_dpkg(dpkg) == {"libc6": "2.41-12+deb13u5", "tzdata": "2026a-1"})

# --- layers and whiteouts, through a fake registry
def layer(files, whiteouts=()):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name in whiteouts:
            tar.addfile(tarfile.TarInfo(name), io.BytesIO(b""))
    return buf.getvalue()

class FakeRegistry:
    def __init__(self, blobs):
        self.blobs = blobs
    def blob(self, ref, digest):
        p = work / digest.replace(":", "_")
        p.write_bytes(self.blobs[digest])
        return p

blobs = {
    "sha256:l1": layer({"var/lib/dpkg/status.d/base": b"Package: base-files\nVersion: 13.8\n",
                        "var/lib/dpkg/status.d/old": b"Package: old\nVersion: 1\n"}),
    "sha256:l2": layer({"var/lib/dpkg/status.d/base": b"Package: base-files\nVersion: 13.9\n"},
                       whiteouts=["var/lib/dpkg/status.d/.wh.old"]),
}
manifest = {"layers": [{"digest": "sha256:l1", "mediaType": "x.gzip"}, {"digest": "sha256:l2", "mediaType": "x.gzip"}]}
files = idd.read_package_files(FakeRegistry(blobs), None, manifest)
ok("later layer wins, whiteout removes", sorted(files) == ["var/lib/dpkg/status.d/base"] and b"13.9" in files["var/lib/dpkg/status.d/base"])

# --- report
old_ref = idd.parse_ref_string(f"debian:trixie-slim@{A}")
new_ref = idd.parse_ref_string(f"debian:trixie-slim@{B}")
cfg_old = {"created": "2026-11-01T00:00:00Z", "config": {"User": "0", "Env": ["PATH=/bin", "A=1"]}}
cfg_new = {"created": "2026-11-20T00:00:00Z", "config": {"User": "65532", "Env": ["PATH=/bin", "B=2"]}}
old = idd.Image(old_ref, A, cfg_old, {"libc6": "2.41-1", "zlib1g": "1.3", "gone": "1"}, "dpkg", 100)
new = idd.Image(new_ref, B, cfg_new, {"libc6": "2.41-2", "zlib1g": "1.3", "new": "2"}, "dpkg", 2048)
md = idd.render_bump(idd.Bump(old_ref, new_ref, {"Dockerfile"}), old, new)
(work / "report.md").write_text(md)
ok("title", md.startswith("### `debian:trixie-slim`"))
ok("counts", "1 changed, 1 added, 1 removed" in md)
ok("changed row", "| `libc6` | 2.41-1 | 2.41-2 |" in md)
ok("added and removed rows", "| `new` | — | 2 |" in md and "| `gone` | 1 | — |" in md)
ok("unchanged package not listed", "zlib1g" not in md)
ok("config user and env", "| User | `\"0\"` | `\"65532\"` |" in md and "Env A" in md and "Env B" in md and "Env PATH" not in md)
same = idd.Image(new_ref, B, cfg_old, dict(old.packages), "dpkg", 100)
ok("rebuild with no package change", "No package changes" in idd.render_bump(idd.Bump(old_ref, new_ref, {"f"}), old, same))
ok("pipes escaped", idd.md("a|b") == "a\\|b")

# --- grype comparison
def grype_doc(*matches):
    return {"matches": [
        {"vulnerability": {"id": v, "severity": sev, "dataSource": f"https://example.test/{v}",
                           "fix": {"versions": fix, "state": "fixed" if fix else "not-fixed"}},
         "artifact": {"name": pkg, "version": ver}}
        for v, sev, pkg, ver, fix in matches]}

gdir = work / "grype"
gdir.mkdir()
(gdir / f"{A[7:]}.json").write_text(json.dumps(grype_doc(
    ("CVE-1", "High", "libssl3", "3.5.7", ["3.5.9"]),
    ("CVE-2", "Low", "zlib1g", "1.3", []),
    ("CVE-3", "Critical", "libc6", "2.41-1", ["2.41-2"]))))
(gdir / f"{B[7:]}.json").write_text(json.dumps(grype_doc(
    ("CVE-2", "Low", "zlib1g", "1.3", []),
    ("CVE-4", "Medium", "pip", "24.0", ["24.1"]))))
md = idd.render_bump(idd.Bump(old_ref, new_ref, {"Dockerfile"}), old, new, gdir)
(work / "grype-report.md").write_text(md)
ok("severity table", "| | Critical | High | Medium | Low | Total |" in md and "| Old | 1 | 1 | 0 | 1 | 3 |" in md and "| New | 0 | 0 | 1 | 1 | 2 |" in md)
ok("fixed section", "Fixed by this bump (2)" in md and "| [CVE-3](https://example.test/CVE-3) | Critical | `libc6` | 2.41-1 |" in md)
ok("fixed sorted by severity", md.index("CVE-3") < md.index("CVE-1"))
ok("new section", "New in this bump (1)" in md and "`pip 24.0` | 24.1 |" in md)
ok("unchanged finding not listed", "CVE-2" not in md)
missing = idd.render_bump(idd.Bump(old_ref, idd.parse_ref_string(f"debian:trixie-slim@{C}"), {"f"}), old, new, gdir)
ok("missing scan said", "No Grype scan of the new image" in missing)
(gdir / f"{C[7:]}.json").write_text(json.dumps(grype_doc(
    ("CVE-1", "High", "libssl3", "3.5.7", ["3.5.9"]),
    ("CVE-2", "Low", "zlib1g", "1.3", []),
    ("CVE-3", "Critical", "libc6", "2.41-1", ["2.41-2"]))))
same_scan = idd.render_bump(idd.Bump(old_ref, idd.parse_ref_string(f"debian:trixie-slim@{C}"), {"f"}), old, new, gdir)
ok("no change in findings", "No vulnerabilities fixed or introduced" in same_scan)
many = grype_doc(*[(f"CVE-{i}", "High", "p", "1", []) for i in range(30)])
(gdir / f"{D[7:]}.json").write_text(json.dumps(many))
capped = idd.render_vulns(idd.load_grype(gdir / f"{D[7:]}.json"), {})
ok("rows capped", "5 more" in capped[-2] if capped[-1] == "" else False)
ok("no grype dir, no section", "Vulnerabilities" not in idd.render_bump(idd.Bump(old_ref, new_ref, {"f"}), old, new))

# --- Python packages
ok("python metadata", idd.parse_python_metadata("Metadata-Version: 2.1\nName: Foo_Bar.baz\nVersion: 1.2.3\n\nVersion: 9\n") == ("foo-bar-baz", "1.2.3"))
ok("python metadata CRLF", idd.parse_python_metadata("Name: x\r\nVersion: 2\r\n\r\nbody") == ("x", "2"))
ok("python metadata without version", idd.parse_python_metadata("Name: x\n") is None)
ok("metadata paths", bool(idd.PY_METADATA_RE.search("usr/lib/python3.13/site-packages/torch-2.6.0.dist-info/METADATA"))
   and bool(idd.PY_METADATA_RE.search("app/deps/foo.egg-info/PKG-INFO"))
   and not idd.PY_METADATA_RE.search("app/torch-2.6.0.dist-info/RECORD"))

sp = "usr/lib/python3/site-packages/"
blobs = {
    "sha256:p1": layer({sp + "a-1.dist-info/METADATA": b"Name: a\nVersion: 1\n",
                        sp + "b-1.dist-info/METADATA": b"Name: b\nVersion: 1\n",
                        "app/x.py": b"print()"}),
    "sha256:p2": layer({sp + "a-2.dist-info/METADATA": b"Name: a\nVersion: 2\n"},
                       whiteouts=[sp + ".wh.a-1.dist-info", sp + ".wh.b-1.dist-info"]),
}
manifest = {"layers": [{"digest": "sha256:p1", "mediaType": "x"}, {"digest": "sha256:p2", "mediaType": "x"}]}
files = idd.read_package_files(FakeRegistry(blobs), None, manifest)
ok("python metadata collected, directory whiteouts applied", sorted(files) == [sp + "a-2.dist-info/METADATA"])

def py_image(ref, py, pkgs=None, db="dpkg"):
    return idd.Image(ref, ref.digest, cfg_old, pkgs if pkgs is not None else {"libc6": "1"}, db, 100, py)

md = idd.render_bump(idd.Bump(old_ref, new_ref, {"f"}),
                     py_image(old_ref, {"torch": "2.6.0", "gone": "1", "same": "1"}),
                     py_image(new_ref, {"torch": "2.15.0", "new": "1", "same": "1"}))
ok("python counts row", "| Python packages | 3 | 3 |" in md)
ok("os section says no changes", "**OS packages (dpkg):** no changes" in md)
ok("python section", "**Python packages:** 1 changed, 1 added, 1 removed" in md and "| `torch` | 2.6.0 | 2.15.0 |" in md)
ok("short table not collapsed", "<details>" not in md)
big_old = {f"p{i}": "1" for i in range(20)}
big_new = {f"p{i}": "2" for i in range(20)}
md = idd.render_bump(idd.Bump(old_ref, new_ref, {"f"}), py_image(old_ref, big_old), py_image(new_ref, big_new))
ok("long table collapsed", "<details>\n<summary><b>Python packages:</b> 20 changed, 0 added, 0 removed</summary>\n\n| Package |" in md and "</details>" in md)

tag_old = idd.parse_ref_string(f"rhasspy/wyoming-whisper:3.9.1@{A}")
tag_new = idd.parse_ref_string(f"rhasspy/wyoming-whisper:3.10.1@{B}")
md = idd.render_bump(idd.Bump(tag_old, tag_new, {"f"}), py_image(tag_old, {"a": "1"}), py_image(tag_new, {"a": "1"}))
ok("tag moved, no package change: not called a rebuild", "although the tag moved (3.9.1 → 3.10.1)" in md and "a rebuild" not in md)
md = idd.render_bump(idd.Bump(old_ref, new_ref, {"f"}), py_image(old_ref, {}, {}, "none"), py_image(new_ref, {}, {}, "none"))
ok("no metadata at all", "No apk, dpkg or Python package metadata" in md)
md = idd.render_bump(idd.Bump(old_ref, new_ref, {"f"}), py_image(old_ref, {"a": "1"}, {}, "none"), py_image(new_ref, {"a": "2"}, {}, "none"))
ok("python only, no OS section", "OS packages" not in md and "| `a` | 1 | 2 |" in md)

print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
PY
