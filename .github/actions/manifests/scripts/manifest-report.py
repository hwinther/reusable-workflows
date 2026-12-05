#!/usr/bin/env python3
"""Builds the Markdown review report for a rendered manifest change.

    manifest-report.py [--run-url URL] [--marker KEY] [--map all|changed] [--note TEXT]
                       [--helm true|false] [--image-sources SPEC --base-root DIR --head-root DIR]
                       NAME BASE.jsonl HEAD.jsonl [NAME BASE HEAD ...]

One section per render, headed by NAME when there is more than one. Inputs are rendered
manifests as one JSON document per line (`yq -o=json -I=0 '.'`). Each section has a change
summary and a Mermaid map of how the resources wire together (Ingress -> Service -> workload ->
Secret/ConfigMap/PVC, ExternalSecret -> SecretStore -> ServiceAccount, Flux
Kustomization/HelmRelease -> source) coloured by change; then a
collapsible dyff per changed resource follows. References to objects outside the rendered set
(the Secrets the cluster repo provides) show as dashed external nodes, so the deploy contract is
visible too. dyff must be on PATH.

--map all draws every resource (an app's deploy dir). --map changed draws only the changed
resources and their direct neighbours, and folds renders without a change into one line, for
whole-cluster renders with hundreds of objects. --note is a footer line. --helm true templates
each changed HelmRelease's chart at both sides (helm_render.py) and reports that too.

Under --map all a render without a change keeps its one-line summary and folds its map. A
changed resource names what changed in it (image, env, probes, ...; change_areas()) on its map
node and in its dyff's summary line.

--image-sources lists the files each image is built from, one `<image>=<path>[,<path>...]` per
line (paths relative to --base-root and --head-root, the base and head checkouts). The renders
only carry placeholder image tags, so a new base image or a changed Dockerfile would otherwise
show as "no change". Each image whose files differ gets an "Image sources" entry: a table of the
`FROM` changes per stage of every Dockerfile, plus a collapsible diff per file. Workloads that
run the image show as "image source changed" in the summary and the map. The image matches a
container's image without tag or digest, exactly or as its last path segments (`api` matches
`ghcr.io/owner/app/api:1.0`).
"""

import difflib
import re

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import helm_render

MARKER = "<!-- manifest-diff -->"
# PR comments are capped at 65536 characters; leave room for the closing note.
BUDGET = 60000
# GitHub's Mermaid gives up past 500 edges; a map this big is unreadable well before that.
MAX_NODES = 80
WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob"}


def load(path):
    objs = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line == "null":
            continue
        obj = helm_render.drop_nulls(json.loads(line))
        # A Helm chart render (helm:<chart>) labels every object with the chart version, so a
        # chart bump would show every object as changed. Kustomize renders don't have it.
        helm_render.drop_chart_labels(obj, None)
        objs[key(obj)] = obj
    return objs


def key(obj):
    meta = obj.get("metadata", {})
    ns = meta.get("namespace")
    return f"{obj['kind']}/{ns + '/' if ns else ''}{meta.get('name', '')}"


def pod_template(obj):
    spec = obj.get("spec", {})
    if obj["kind"] == "CronJob":
        return spec.get("jobTemplate", {}).get("spec", {}).get("template", {})
    return spec.get("template", {}) if obj["kind"] in WORKLOADS else {}


def refs(obj):
    """Yields (kind, name, label) for everything this object points at by name."""
    kind, spec = obj["kind"], obj.get("spec", {})
    if kind == "Ingress":
        by_svc = {}
        default = spec.get("defaultBackend", {}).get("service", {}).get("name")
        if default:
            by_svc.setdefault(default, []).append("default")
        for rule in spec.get("rules", []):
            for p in rule.get("http", {}).get("paths", []):
                svc = p.get("backend", {}).get("service", {}).get("name")
                if svc:
                    by_svc.setdefault(svc, []).append(p.get("path", "/"))
        for svc, paths in by_svc.items():
            yield "Service", svc, " ".join(paths)
    elif kind == "HTTPRoute":
        for rule in spec.get("rules", []):
            for b in rule.get("backendRefs", []):
                yield b.get("kind", "Service"), b["name"], ""
    elif kind == "ExternalSecret":
        store = spec.get("secretStoreRef", {})
        if store.get("name"):
            yield store.get("kind", "SecretStore"), store["name"], "store"
    elif kind in ("SecretStore", "ClusterSecretStore"):
        # Workload identity providers log in as a service account: azurekv (serviceAccountRef),
        # gcpsm (auth.workloadIdentity), aws (auth.jwt), vault/OpenBao (auth.kubernetes, or
        # auth.jwt.kubernetesServiceAccountToken).
        for provider in spec.get("provider", {}).values():
            if not isinstance(provider, dict):
                continue
            auth = provider.get("auth", {}) if isinstance(provider.get("auth"), dict) else {}
            jwt = auth.get("jwt", {})
            sa = (
                provider.get("serviceAccountRef")
                or auth.get("workloadIdentity", {}).get("serviceAccountRef")
                or jwt.get("serviceAccountRef")
                or auth.get("kubernetes", {}).get("serviceAccountRef")
                or jwt.get("kubernetesServiceAccountToken", {}).get("serviceAccountRef")
            )
            if isinstance(sa, dict) and sa.get("name"):
                yield "ServiceAccount", sa["name"], "logs in as"
    elif kind == "FederatedIdentityCredential":
        # Azure Service Operator: the subject names the service account it trusts.
        subject = spec.get("subject", "")
        if subject.startswith("system:serviceaccount:"):
            yield "ServiceAccount", subject.rsplit(":", 1)[-1], "trusts"
    elif kind == "HorizontalPodAutoscaler":
        target = spec.get("scaleTargetRef", {})
        yield target.get("kind"), target.get("name"), "scales"
    elif kind == "Kustomization" and "sourceRef" in spec:
        yield spec["sourceRef"].get("kind"), spec["sourceRef"].get("name"), "source"
        for s in spec.get("postBuild", {}).get("substituteFrom", []):
            yield s.get("kind"), s.get("name"), "substitute"
    elif kind == "HelmRelease":
        chart = spec.get("chart", {}).get("spec", {}).get("sourceRef")
        if chart:
            yield chart.get("kind"), chart.get("name"), "chart"
        if "chartRef" in spec:
            yield spec["chartRef"].get("kind"), spec["chartRef"].get("name"), "chart"
        for v in spec.get("valuesFrom", []):
            yield v.get("kind"), v.get("name"), "values"

    pod = pod_template(obj).get("spec", {})
    if not pod:
        return
    if pod.get("serviceAccountName"):
        yield "ServiceAccount", pod["serviceAccountName"], ""
    for s in pod.get("imagePullSecrets", []):
        yield "Secret", s["name"], "pull"
    for v in pod.get("volumes", []):
        if "secret" in v:
            yield "Secret", v["secret"]["secretName"], "volume"
        if "configMap" in v:
            yield "ConfigMap", v["configMap"]["name"], "volume"
        if "persistentVolumeClaim" in v:
            yield "PersistentVolumeClaim", v["persistentVolumeClaim"]["claimName"], ""
    for c in pod.get("initContainers", []) + pod.get("containers", []):
        for e in c.get("envFrom", []):
            if "secretRef" in e:
                yield "Secret", e["secretRef"]["name"], "env"
            if "configMapRef" in e:
                yield "ConfigMap", e["configMapRef"]["name"], "env"
        for e in c.get("env", []):
            src = e.get("valueFrom", {})
            if "secretKeyRef" in src:
                yield "Secret", src["secretKeyRef"]["name"], "env"
            if "configMapKeyRef" in src:
                yield "ConfigMap", src["configMapKeyRef"]["name"], "env"


def namespace(obj):
    return obj.get("metadata", {}).get("namespace")


def selects(selector, obj, ns):
    labels = pod_template(obj).get("metadata", {}).get("labels", {})
    return (
        bool(selector)
        and namespace(obj) == ns
        and all(labels.get(k) == v for k, v in selector.items())
    )


def edges(objs):
    """Edges between keys in objs, plus targets that aren't in objs (as `ext:<key>`). A
    reference resolves within the referrer's namespace, so a whole-cluster render with the same
    name in many namespaces wires up correctly; an app render has no namespaces at all."""
    by_name = {
        (o["kind"], namespace(o), o["metadata"].get("name")): k for k, o in objs.items()
    }
    # A Secret that an ExternalSecret in the render creates is the ExternalSecret's, not an
    # external dependency.
    for k, o in objs.items():
        if o["kind"] == "ExternalSecret":
            target = o.get("spec", {}).get("target", {}).get("name") or o["metadata"].get("name")
            by_name.setdefault(("Secret", namespace(o), target), k)
    out = set()
    for k, obj in objs.items():
        ns = namespace(obj)
        for kind, name, label in refs(obj):
            target = by_name.get((kind, ns, name))
            if target is None:
                target = f"ext:{kind}/{ns + '/' if ns else ''}{name}"
            out.add((k, target, label))
        selector = None
        if obj["kind"] == "Service":
            selector = obj.get("spec", {}).get("selector")
        elif obj["kind"] == "PodDisruptionBudget":
            selector = obj.get("spec", {}).get("selector", {}).get("matchLabels")
        if not selector:
            continue
        for k2, o2 in objs.items():
            if selects(selector, o2, ns):
                out.add(
                    (k, k2, "protects" if obj["kind"] == "PodDisruptionBudget" else "")
                )
    return out


# Summary wording and map style per status. `rebuilt` is a resource whose render didn't change
# but whose image is built from files that did (--image-sources).
STATUSES = {
    "changed": "changed",
    "added": "added",
    "removed": "removed",
    "rebuilt": "image source changed",
    "unchanged": "unchanged",
}
DIFFED = ("changed", "added", "removed")


def image_repo(ref):
    """The image without digest or tag: ghcr.io/owner/app/api:1.0@sha256:... -> ghcr.io/owner/app/api."""
    ref = ref.split("@", 1)[0]
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    return ref[:colon] if colon > slash else ref


def image_matches(key, ref):
    repo = image_repo(ref)
    return repo == key or repo.endswith("/" + key)


def images(obj):
    pod = pod_template(obj).get("spec", {})
    return [
        c["image"]
        for c in pod.get("initContainers", []) + pod.get("containers", [])
        if "image" in c
    ]


def uses_any(obj, keys):
    return any(image_matches(k, ref) for k in keys for ref in images(obj))


def parse_image_sources(spec):
    sources = []
    for line in spec.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        image, sep, paths = line.partition("=")
        paths = [p.strip() for p in paths.split(",") if p.strip()]
        if not sep or not image.strip() or not paths:
            sys.exit(
                f"--image-sources: expected <image>=<path>[,<path>...], got '{line}'"
            )
        sources.append((image.strip(), paths))
    return sources


def is_dockerfile(path):
    name = Path(path).name.lower()
    return "dockerfile" in name or "containerfile" in name


ARG_REF = re.compile(r"\$\{(\w+)(?::?[-+]([^}]*))?\}|\$(\w+)")


def from_lines(text):
    """[(stage, image)] for each stage of a Dockerfile, with the global ARG defaults (ARGs
    before the first FROM) substituted. A stage is named by its `AS` alias or `#<index>`. A FROM
    that builds on an earlier stage is left out: its base image is reported with that stage."""
    text = re.sub(r"\\\r?\n", " ", text)
    args, stages, names = {}, [], set()
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        op = words[0].upper()
        if op == "ARG" and not stages and len(words) > 1:
            name, _, value = words[1].partition("=")
            args[name] = value.strip("\"'")
        elif op == "FROM":
            rest = [w for w in words[1:] if not w.startswith("--")]
            if not rest:
                continue
            image = ARG_REF.sub(
                lambda m: args.get(m.group(1) or m.group(3), m.group(2) or ""), rest[0]
            )
            stage = (
                rest[2]
                if len(rest) > 2 and rest[1].upper() == "AS"
                else f"#{len(stages)}"
            )
            stages.append(stage)
            names.add(stage.lower())
            if image.lower() in names - {stage.lower()}:
                continue
            yield stage, image


def read_or_empty(path):
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def image_source_changes(sources, base_root, head_root):
    """[(image, rows, diffs)] for each image whose source files differ between base and head.
    rows: (path, stage, base image, head image) per changed FROM; diffs: (path, unified diff)."""
    out = []
    for image, paths in sources:
        rows, diffs = [], []
        for path in paths:
            old, new = (read_or_empty(Path(root, path)) for root in (base_root, head_root))
            if old == new:
                continue
            if is_dockerfile(path):
                a = dict(from_lines(old))
                b = dict(from_lines(new))
                for stage in list(a) + [s for s in b if s not in a]:
                    if a.get(stage) != b.get(stage):
                        rows.append((path, stage, a.get(stage), b.get(stage)))
            diff = difflib.unified_diff(
                old.splitlines(keepends=True),
                new.splitlines(keepends=True),
                f"a/{path}",
                f"b/{path}",
            )
            diffs.append((path, "".join(diff).rstrip("\n")))
        if diffs:
            out.append((image, rows, diffs))
    return out


def image_sources_section(changes):
    """The report section for the image sources that changed, and its per-file diffs."""
    lines, details = ["#### Image sources", ""], []
    for image, rows, diffs in changes:
        files = ", ".join(f"`{p}`" for p, _ in diffs)
        if rows:
            lines += [
                f"`{image}` ({files}):",
                "",
                "| File | Stage | Base | Head |",
                "| --- | --- | --- | --- |",
            ]
            for path, stage, old, new in rows:
                old, new = (f"`{i}`" if i else "_none_" for i in (old, new))
                lines.append(f"| `{path}` | `{stage}` | {old} | {new} |")
            lines.append("")
        else:
            lines += [f"`{image}`: {files} changed; the base images are the same.", ""]
        for path, diff in diffs:
            fence = "````" if "```" in diff else "```"
            details.append(
                f"<details><summary><b>image source</b> {image} → {path}</summary>\n\n"
                f"{fence}diff\n{diff}\n{fence}\n\n</details>"
            )
    return "\n".join(lines) + "\n", details


# Container fields, grouped under the names a reviewer scans for.
CONTAINER_AREAS = {
    "image": "image",
    "env": "env",
    "envFrom": "env",
    "livenessProbe": "probes",
    "readinessProbe": "probes",
    "startupProbe": "probes",
    "resources": "resources",
    "securityContext": "securityContext",
    "volumeMounts": "volumes",
    "ports": "ports",
    "command": "command",
    "args": "command",
}
POD_AREAS = {
    "volumes": "volumes",
    "securityContext": "securityContext",
    "serviceAccountName": "serviceAccount",
    "nodeSelector": "scheduling",
    "affinity": "scheduling",
    "tolerations": "scheduling",
    "topologySpreadConstraints": "scheduling",
    "priorityClassName": "scheduling",
}
# Shown on a map node; the dyff summary line lists all of them.
MAX_NODE_AREAS = 3


def changed_paths(a, b, path=()):
    """Paths (tuples of keys) where a and b differ. A list of named items (containers, env,
    volumes, ports) is matched by name, so a reorder or an added item lands on that item."""
    if a == b:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for k in list(a) + [k for k in b if k not in a]:
            yield from changed_paths(a.get(k), b.get(k), path + (k,))
        return
    named = (
        isinstance(a, list)
        and isinstance(b, list)
        and all(isinstance(i, dict) and "name" in i for i in a + b)
    )
    if named:
        old = {i["name"]: i for i in a}
        new = {i["name"]: i for i in b}
        for name in list(old) + [n for n in new if n not in old]:
            yield from changed_paths(old.get(name), new.get(name), path + (name,))
        return
    yield path


def pod_spec_path(kind):
    if kind == "CronJob":
        return ("spec", "jobTemplate", "spec", "template", "spec")
    return ("spec", "template", "spec") if kind in WORKLOADS else None


def area(kind, path):
    """The reviewer-facing name for one changed path: a group (image, env, probes, scheduling,
    ...) inside a pod template, else the field under spec, else the top-level field."""
    if not path:
        return kind
    for i, part in enumerate(path):
        # The object's own metadata, or a pod template's.
        if part == "metadata" and (i == 0 or path[i - 1] == "template"):
            field = path[i + 1] if len(path) > i + 1 else "metadata"
            return field if field in ("labels", "annotations") else f"metadata.{field}"
    pod = pod_spec_path(kind)
    if pod and path[: len(pod)] == pod:
        rest = path[len(pod) :]
        if not rest:
            return "pod"
        if rest[0] in ("containers", "initContainers"):
            return CONTAINER_AREAS.get(rest[2], rest[2]) if len(rest) > 2 else "containers"
        return POD_AREAS.get(rest[0], rest[0])
    if path[0] == "spec" and len(path) > 1:
        return path[1]
    return path[0]


def change_areas(kind, old, new):
    """What changed in a resource, in first-seen order: ['image', 'env', 'replicas']."""
    out = []
    for path in changed_paths(old, new):
        name = area(kind, path)
        if name not in out:
            out.append(name)
    return out


def areas_text(areas, limit=None):
    if limit and len(areas) > limit:
        return ", ".join(areas[:limit]) + f" +{len(areas) - limit}"
    return ", ".join(areas)


def label(text):
    return text.replace('"', "#quot;")


def short_image(image):
    return image.split("@")[0].rsplit("/", 1)[-1]


def node_text(k, obj, rebuilt=False, areas=()):
    """The resource key plus what a reviewer looks for first: images, chart version, path, and
    for a changed resource what changed in it."""
    lines = [k]
    lines += [
        short_image(c["image"])
        for c in pod_template(obj).get("spec", {}).get("containers", [])
        if "image" in c
    ]
    spec = obj.get("spec", {})
    if obj["kind"] == "HelmRelease":
        chart = spec.get("chart", {}).get("spec", {})
        if chart.get("chart"):
            lines.append(f"{chart['chart']} {chart.get('version', '')}".strip())
    elif obj["kind"] in ("Kustomization", "OCIRepository", "GitRepository"):
        ref = spec.get("ref", {})
        for field in ("tag", "semver", "digest", "branch"):
            if ref.get(field):
                lines.append(f"{field} {ref[field]}")
                break
        if obj["kind"] == "Kustomization" and spec.get("path"):
            lines.append(spec["path"])
    if areas:
        lines.append(f"<i>{areas_text(areas, MAX_NODE_AREAS)}</i>")
    if rebuilt:
        lines.append("<i>image source changed</i>")
    return "<br/>".join(lines)


def mermaid(base, head, status, scope="all", rebuilt=frozenset()):
    """The resource map, or None when there is nothing (or too much) to draw."""
    every = {**{k: base[k] for k in status if status[k] == "removed"}, **head}
    all_edges = edges(head) | {e for e in edges(base) if status.get(e[0]) == "removed"}
    if scope == "changed":
        focus = {k for k, s in status.items() if s != "unchanged"}
        keep = set(focus)
        for src, dst, _ in all_edges:
            if src in focus or dst in focus:
                keep.update((src, dst))
        all_edges = {e for e in all_edges if e[0] in focus or e[1] in focus}
        shown = {k: every[k] for k in keep if k in every}
    else:
        shown = every
    if not shown:
        return None
    externals = sorted({t for _, t, _ in all_edges if t.startswith("ext:")})
    if len(shown) + len(externals) > MAX_NODES:
        return f"_Map left out: {len(shown) + len(externals)} resources is too many to draw._"
    ids = {k: f"n{i}" for i, k in enumerate(sorted(shown))}
    lines = ["```mermaid", "graph LR"]
    for k in sorted(shown):
        areas = (
            change_areas(shown[k]["kind"], base[k], head[k])
            if status[k] == "changed"
            else ()
        )
        text = node_text(k, shown[k], k in rebuilt, areas)
        lines.append(f'  {ids[k]}["{label(text)}"]:::{status[k]}')
    for target in externals:
        ids[target] = f"x{len(ids)}"
        lines.append(f'  {ids[target]}(["{label(target[4:])}"]):::external')
    for src, dst, text in sorted(all_edges):
        arrow = "-.->" if dst.startswith("ext:") else "-->"
        if text:
            arrow += f'|"{label(text)}"|'
        lines.append(f"  {ids[src]} {arrow} {ids[dst]}")
    lines += [
        "  classDef added fill:#d3f9d8,stroke:#2b8a3e,color:#1b4332",
        "  classDef changed fill:#fff3bf,stroke:#e67700,color:#5c3c00",
        "  classDef removed fill:#ffe3e3,stroke:#c92a2a,color:#5c0011,stroke-dasharray:4",
        "  classDef rebuilt fill:#d0ebff,stroke:#1971c2,color:#0b2e4f",
        "  classDef unchanged fill:#f1f3f5,stroke:#868e96,color:#212529",
        "  classDef external fill:none,stroke:#868e96,color:#495057,stroke-dasharray:4",
        "```",
    ]
    return "\n".join(lines)


def dyff(old, new, tmp):
    a, b = Path(tmp, "from.json"), Path(tmp, "to.json")
    a.write_text(json.dumps(old), encoding="utf-8")
    b.write_text(json.dumps(new), encoding="utf-8")
    result = subprocess.run(
        [
            shutil.which("dyff") or "dyff",
            "between",
            "--omit-header",
            "--output",
            "github",
            "--color",
            "off",
            str(a),
            str(b),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout.strip()


def as_yaml(obj):
    """yq ships on the GitHub runners; fall back to JSON where it doesn't."""
    try:
        text = subprocess.run(
            ["yq", "-p=json", "-o=yaml", "-P", "."],
            input=json.dumps(obj),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
        return f"```yaml\n{text}\n```"
    except (OSError, subprocess.CalledProcessError):
        return f"```json\n{json.dumps(obj, indent=2)}\n```"


def classify(base, head):
    status = {}
    for k in base.keys() | head.keys():
        if k not in base:
            status[k] = "added"
        elif k not in head:
            status[k] = "removed"
        else:
            same = json.dumps(base[k], sort_keys=True) == json.dumps(
                head[k], sort_keys=True
            )
            status[k] = "unchanged" if same else "changed"
    return status


def summarize(status):
    counts = {s: sum(1 for v in status.values() if v == s) for s in STATUSES}
    summary = ", ".join(f"{n} {STATUSES[s]}" for s, n in counts.items() if n) or "empty"
    return summary, any(n for s, n in counts.items() if s != "unchanged")


def resource_details(base, head, status, tmp, prefix=""):
    details = []
    for k in sorted(
        (k for k in status if status[k] in DIFFED),
        key=lambda k: (DIFFED.index(status[k]), k),
    ):
        summary = f"<b>{status[k]}</b> {prefix}{k}"
        if status[k] == "changed":
            body = f"```diff\n{dyff(base[k], head[k], tmp)}\n```"
            areas = change_areas(head[k]["kind"], base[k], head[k])
            if areas:
                summary += f": {areas_text(areas)}"
        elif status[k] == "added":
            body = as_yaml(head[k])
        else:
            body = "Pruned by Flux when this version is applied."
        details.append(
            f"<details><summary>{summary}</summary>\n\n{body}\n\n</details>"
        )
    return details


def chart_section(k, base, head, tmp, prefix=""):
    """The templated chart of one changed HelmRelease, base vs head: lines and details."""
    lines = ["", f"##### `{k}` chart", ""]
    old, old_notes = (
        helm_render.render(base[k], base, tmp, key) if k in base else ({}, [])
    )
    new, notes = helm_render.render(head[k], head, tmp, key)
    if new is None:
        lines.append("Not templated: " + "; ".join(notes) + ".")
        return lines, []
    if old is None:
        notes.append(
            "the base didn't template ("
            + "; ".join(old_notes)
            + "), so all of it shows as added"
        )
        old = {}
    status = classify(old, new)
    summary, changed = summarize(status)
    lines.append(
        f"{summary}." if changed else f"No change in the templated chart ({summary})."
    )
    if notes:
        lines.append("")
        lines.append("_" + "; ".join(n[0].upper() + n[1:] for n in notes) + "._")
    drawing = mermaid(old, new, status, "changed") if changed else None
    if drawing:
        lines += ["", drawing]
    return lines, resource_details(old, new, status, tmp, prefix=f"{prefix}{k} → ")


def section(name, base, head, tmp, scope="all", helm=False, rebuilt_images=()):
    """Summary + map for one render, plus its per-resource details as a separate list so the
    caller can stop adding details when the comment budget runs out. None for an unchanged
    render under scope changed; under scope all its map is folded. With helm, each changed
    HelmRelease's chart is templated at both sides and reported the same way, below the
    render's own map. A resource running one of rebuilt_images is `rebuilt` if its render
    didn't change."""
    status = classify(base, head)
    rebuilt = {k for k, o in head.items() if rebuilt_images and uses_any(o, rebuilt_images)}
    for k in rebuilt:
        if status[k] == "unchanged":
            status[k] = "rebuilt"
    summary, changed = summarize(status)
    if scope == "changed" and not changed:
        return None
    lines = [f"#### `{name}`", ""] if name else []
    lines.append(f"{summary}." if changed else f"No change ({summary}).")
    drawing = mermaid(base, head, status, scope, rebuilt)
    if drawing and not changed:
        drawing = f"<details><summary>Resource map</summary>\n\n{drawing}\n\n</details>"
    if drawing:
        lines += ["", drawing]
    # With several renders the same resource can change in each; name the render.
    prefix = f"{name} → " if name else ""
    details = resource_details(base, head, status, tmp, prefix)
    if helm:
        for k in sorted(k for k in status if status[k] in ("changed", "added")):
            if head[k]["kind"] == "HelmRelease":
                chart_lines, chart_details = chart_section(k, base, head, tmp, prefix)
                lines += chart_lines
                details += chart_details
    return "\n".join(lines) + "\n", details


DEFAULT_NOTE = "Placeholder image tags; the release job pins tag@digest."


def main():
    args = sys.argv[1:]
    run_url, marker, scope, note, helm = "", MARKER, "all", DEFAULT_NOTE, False
    image_spec, base_root, head_root = "", "", ""
    while args and args[0].startswith("--"):
        if len(args) < 2:
            sys.exit(__doc__)
        flag, value, args = args[0], args[1], args[2:]
        if flag == "--run-url":
            run_url = value
        elif flag == "--marker":
            marker = f"<!-- {value} -->"
        elif flag == "--map":
            if value not in ("all", "changed"):
                sys.exit(f"--map must be all or changed, got {value}")
            scope = value
        elif flag == "--note":
            note = value
        elif flag == "--helm":
            helm = value == "true"
        elif flag == "--image-sources":
            image_spec = value
        elif flag == "--base-root":
            base_root = value
        elif flag == "--head-root":
            head_root = value
        else:
            sys.exit(f"unknown flag {flag}")
    if not args or len(args) % 3:
        sys.exit(__doc__)
    renders = [args[i : i + 3] for i in range(0, len(args), 3)]
    named = len(renders) > 1
    sources = parse_image_sources(image_spec)
    if sources and not (base_root and head_root):
        sys.exit("--image-sources needs --base-root and --head-root")
    changes = image_source_changes(sources, base_root, head_root) if sources else []
    rebuilt_images = [image for image, _, _ in changes]

    report = f"{marker}\n### Rendered manifests\n\n"
    pending = []
    quiet = []
    with tempfile.TemporaryDirectory() as tmp:
        for name, base_path, head_path in renders:
            result = section(
                name if named else "",
                load(base_path),
                load(head_path),
                tmp,
                scope,
                helm,
                rebuilt_images,
            )
            if result is None:
                quiet.append(name)
                continue
            text, details = result
            report += text + "\n"
            pending.append(details)
    if quiet:
        if len(quiet) == len(renders):
            report += "No change in any render.\n\n"
        else:
            report += "No change: " + ", ".join(f"`{n}`" for n in quiet) + ".\n\n"
    if changes:
        text, details = image_sources_section(changes)
        report += text + "\n"
        pending.append(details)
    # Maps and summaries always go in; details fill what's left of the budget, in render order.
    left_out = 0
    for details in pending:
        for d in details:
            if left_out or len(report) + len(d) > BUDGET:
                left_out += 1
                continue
            report += d + "\n\n"
    if left_out:
        report += f"_{left_out} resource diff(s) left out for size"
        report += f"; see the [workflow run]({run_url})._\n" if run_url else "._\n"
    footer = " ".join(
        part for part in (note, f"[Run]({run_url})" if run_url else "") if part
    )
    if footer:
        report += f"\n<sub>{footer}</sub>\n"
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(report)


if __name__ == "__main__":
    main()
