# reusable-workflows

Reusable workflows, build and deploy for Node, .NET, Python, and Docker — plus composable building blocks for container supply-chain (SBOM, Grype, Cosign, build provenance), GitVersion, and security scanning.

## Available reusable workflows

Reference as `uses: hwinther/reusable-workflows/.github/workflows/<file>@v1`.

**Runner choice:** `pr-build`, `docker-container`, `gitversion`, `build-image-docker`, `scan-image`, `playwright-e2e`, `image-push`, `quality-artifact`, `gitops-preview-upsert`, `gitops-preview-teardown`, `tag-and-release`, `prune-ghcr` and `format-and-create-pr` take a `runs_on` input (default `ubuntu-latest`). Set it to `self-hosted` (or another label) to keep a private repo's runs off the GitHub-hosted minutes quota. Each input's description lists what the runner needs.

### Build & PR checks
- **`pr-build.yml`** — single PR-build entry point. Detects which stacks changed against the PR base and conditionally runs `node-build` and/or `dotnet-build` (on `push` and `schedule` every enabled stack runs; `runs_on` picks the runner, e.g. `self-hosted` for a private repo), plus optional ReSharper InspectCode and TODO commenter, and a Semgrep CE scan (`semgrep_enabled`, on by default; `false` opts out) that reports only the findings a PR adds. Posts one combined PR comment.
- **`playwright-e2e.yml`** — downloads images produced by `build-and-scan-*.yml`, runs Playwright via `docker compose up --wait`, posts a sticky PR summary (expected failures from `test.fail()` are counted and listed apart from passed tests, with their reason, and a `test.fail` test that passes is flagged), uploads the HTML report + traces + compose logs. When the stack does not come up it names the faulty services (exited, unhealthy, a one-shot that never finished, or blocked behind one) in the step log, the job summary and the PR comment, and uploads one log file per service as `e2e-compose-logs`.
- **`nightly-preview-e2e.yml`** — deploys `manifests:main` to an ephemeral `nightly` preview env (`gitops-preview-upsert.yml`), runs the whole e2e suite against it through the real edge, IdP and cluster (`playwright-e2e.yml`, in the `ghcr.io/wshno/playwright-config` runner image for the suite's lock file), tears it down, and keeps one issue open while the scheduled run is red. The caller sets the schedule; inputs cover the app name, readiness path, host, database, report/coverage paths and the Playwright command.
- **`e2e-coverage-summary.yml`** — merges the unit tests' coverage (the run's `quality-node` artifact, or `unit_coverage_command` when the run has none) with the Playwright run's browser coverage (`e2e-coverage`, from `@wshno/playwright-config`'s `monocartReporter`/`coverageTest`) and posts unit, e2e and combined line coverage as a job summary and a sticky PR comment. Informational. Callers grant `contents: read` and `pull-requests: write`.
- **`pr-report.yml`** — one PR comment for every report of a commit (builds, tests, image scans, e2e, previews). Jobs add sections with the `pr-report-section` action; this workflow, called from a `workflow_run` caller, collects them from all the commit's runs and keeps one sticky comment. `pr-build.yml` adds its builds with `pr_report_enabled: true`. `running_workflows` limits which unfinished workflows it lists as running. See [docs/pr-report.md](docs/pr-report.md).

### Container build, scan, push
- **`docker-container.yml`** — gitversion → `docker buildx` → SBOM (Anchore) → Grype scan → push to GHCR → Cosign keyless sign → Cosign CycloneDX + vuln attestations → GitHub build provenance attestation. Single-job, push-always. Supports multi-arch (`platforms`), per-arch scanning, and `build_args` for base-image chaining. `runs_on` moves every job to another runner label, e.g. `self-hosted` for private repos out of hosted minutes.
- **`dotnet-container.yml`** — same pipeline as above using `dotnet publish -t:PublishContainer` for the build.
- **`build-and-scan-docker.yml`** / **`build-and-scan-dotnet.yml`** — same build + SBOM + Grype gate **without** push. Uploads the loaded image as a workflow artifact for byte-identical hand-off to e2e and an optional later push.
- **`build-image-docker.yml`** / **`build-image-dotnet.yml`** — build only, for the split PR pipeline. On same-repo PRs the image is pushed to a staging tag `pr-<N>-<sha7>` and handed on as `repo@digest` (output `image`). Dependabot, fork and non-PR runs fall back to a workflow artifact. Docker builds use a registry layer cache (`:buildcache`). Callers grant `packages: write`.
- **`scan-image.yml`** — SBOM + Grype gate for the `image` hand-off of `build-image-*.yml`, as its own workflow so it runs next to e2e instead of before it. Same scan outputs as `build-and-scan-*.yml`.
- **`image-push.yml`** — takes an artifact (`build-and-scan-*.yml`) or the `image` hand-off of `build-image-*.yml`. An artifact is loaded and checked against the build-time digest, then pushed. A staging ref is copied to the final tags in the registry and its digest asserted unchanged. Then `_push-image-with-signatures` (sign + attest + provenance). Caller owns the `if:` gate (PR label, branch, …).
- **`prune-ghcr.yml`** — deletes orphaned GHCR manifests: untagged non-referrer manifests, prerelease tags for branches no longer on origin, tags of closed pull requests (`pr-<N>`, `X.Y.Z-PullRequest<N>.<n>`), and signatures/attestations whose parent is pruned or gone (cosign legacy `.sig`/`.att`/`.sbom` tags, `sha256-<digest>` referrers-tag indexes, untagged OCI 1.1 referrers). Callers grant `contents: read`, `packages: write` and `pull-requests: read`.

### Package publishing
- **`npm-deploy.yml`** — publishes to GitHub Packages (or any npm registry); uses `--tag alpha` when `is_alpha=true`.
- **`nuget-deploy.yml`** — packs every `IsPackable=true` project in a solution and pushes to a NuGet feed.
- **`pypi-deploy.yml`** — builds + checks a Python distribution and uploads it as a workflow artifact. Caller runs `pypa/gh-action-pypi-publish` themselves so PyPI's `job_workflow_ref` trusted-publisher binding stays narrow.
- **`package-deploy.yml`** — layer-2 fanout: computes one shared version, optionally change-detects per ecosystem, then calls the per-ecosystem layer-1 workflows (npm/nuget/pypi).

### Versioning & releases
- **`gitversion.yml`** — thin wrapper around the `gitversion` composite action.
- **`tag-and-release.yml`** — creates `vX.Y.Z` tag (+ floating `vX.Y` and `vX` when `floating_tags=true`) and a GitHub Release. In `auto` mode, bumps minor from the latest tag.
- **`validate-version.yml`** — runs `scripts/validate-version-refs.mjs` to enforce that internal `uses:` refs match `.version-major` and that no `@main`/`@HEAD` floats slip in.

### Maintenance & quality
- **`quality-artifact.yml`** — collects the run's `quality-*` workflow artifacts (unit test results and coverage from `node-build`/`dotnet-build`, Playwright JSON from `playwright-e2e.yml`, Grype JSON from the scans) and publishes them as the signed OCI artifact `ghcr.io/<owner>/<repo>/quality:<tag>`. Schema and formats: [docs/quality-artifact.md](docs/quality-artifact.md). Callers grant `contents: read`, `packages: write` and `id-token: write`.
- **`pages.yml`** — builds and deploys the repo's GitHub Pages site from layers given as lines: `badges[:<run-id>]` (status badges from the `quality-summary` artifact), `dir:<repo-path>=<site-path>` (e.g. plain HTML) and `artifact:<name>=<site-path>`. Every deploy writes `site-manifest.json`, so layers a run does not mention are carried forward and several workflows can each publish their own. [docs/pages.md](docs/pages.md), badges in [docs/badges.md](docs/badges.md). Callers grant `actions: read`, `contents: read`, `pages: write` and `id-token: write`.
- **`stryker.yml`** — Stryker mutation testing for .NET (off by default — current MTP/dotnet-stryker hangs) and/or Node (on by default). Each is gated by an input flag.
- **`format-and-create-pr.yml`** — formatter PRs. `mode: format` needs no inputs: it detects what the repo has and runs every formatter that applies in one PR (`jb cleanupcode` per tracked `*.slnx`, `prettier --write` per npm project that depends on prettier, `ruff format` when Ruff is configured, `gofmt` with a `go.mod`); an optional `.github/format.yml` excludes paths, lists solutions or turns a formatter off (see [`_format-detect`](.github/actions/_format-detect/scripts/detect.sh)). `mode: eslint-fix` runs `eslint --fix` the same way in a PR of its own. `mode: blame-ignore-revs` syncs `.git-blame-ignore-revs` from the merged formatter commits. The single-tool modes `cleanupcode` (one solution) and `ruff-format` remain for existing callers. wshno/devops syncs a thin `format.yml` caller to the code repos.
- **`dependabot-update-dotnet-lockfiles.yml`** — for `pull_request_target`: on labelled dependabot PRs, refreshes `packages.lock.json` files and pushes back to the PR branch. Restores every tracked `.sln`/`.slnx` unless `solution_path`/`solution_name` are given; restores in a job without credentials, then pushes only the changed lockfiles from a second job with a GitHub App token (`app_client_id` + `app_private_key`, optionally from a main-only `environment`) or a `WORKFLOW_TOKEN` PAT. Public repos need an Actions policy that allows `pull_request_target` for the caller (GitHub blocks it by default since 2026-12-02).
- **`image-digest-diff.yml`** — for Dependabot and Renovate digest bumps (`image:tag@sha256:old` → `@sha256:new`), which come without a changelog: pulls both digests of every image the PR re-pins and keeps a sticky PR comment with the OS packages (apk/dpkg) and Python packages (pip metadata) changed, added and removed, the image config changes and the Grype findings each bump fixes and introduces. Report only, no checkout. Inputs `runs_on`, `platform_arch` (default `amd64`), `grype_scan` (default `true`), `registry_auth_host` (default `ghcr.io`, where the job's token pulls the repo's private images). Callers grant `contents: read`, `packages: read` and `pull-requests: write`.

### Security scanning
- **`poutine.yml`** — Actions-targeted SAST; uploads SARIF to Code Scanning.
- **`zizmor.yml`** — Actions-targeted SAST; uploads SARIF to Code Scanning.

## Available composite actions

Reference as `uses: hwinther/reusable-workflows/.github/actions/<name>@v1`.

- **`node-build`** — npm install + typecheck + build + `lint:ci` + `coverage:ci`. Every step runs even on prior failure; output is parsed into GitHub annotations and a combined PR-comment markdown blob (`pr-comment` output). A step that exits non-zero without a recognised error line (a crash, a missing binary, an out-of-memory kill) fails with the last lines of its output instead of reading as a success, and a stop at a step that reports nothing (setup, the extra command) is said in the comment.
- **`dotnet-build`** — `dotnet restore --locked-mode` + build + test (Microsoft.Testing.Platform + coverlet + xunit trx) + ReportGenerator coverage (merged over every test project; a per-assembly table with health marks, and source-generated code left out by `coverage_file_filters`). Same fail-late + `pr-comment` pattern as `node-build`. Both also output `summary` (e.g. `51/51 tests · 84.2 % lines · 3 warnings`, failures first) and `status` (`warning` for warnings only), which `pr-build` puts in the PR report's table. Tests are skipped when restore or build failed.
- **`python-build`** — ruff + mypy + pytest + `python -m build`. Same fail-late + `pr-comment` pattern.
- **`go-build`** — `go mod download/verify` + `gofmt -l` + `go vet` + `go build` + `go test -race` (JUnit via gotestsum, coverage converted to Cobertura). Same fail-late + `pr-comment` pattern; Go version from `go.mod` unless `go_version` is set.
- **`changed-files`** — whether a pull request touches files matching `patterns` (EREs, one per line), from the PR files API without a checkout; `changed` is always `true` outside a pull request. For a workflow that must always report a required check but gates its expensive jobs on paths, in place of `on.pull_request.paths` (a paths-skipped workflow never reports, so its required check would block). Needs `pull-requests: read`.
- **`gitversion`** — runs GitVersion and emits `version`, `is_alpha`, container `deploy_tag` / `container_image_tags` / `image_tags`. Branches on whether `github.ref_name` is `main`, a `v*` tag, or anything else (alpha).
- **`package-version`** — computes a version from the latest reachable `v[X.Y.Z]` tag + commit count, in either `semver` or `pep440` format. Used by `package-deploy.yml` to share one version across ecosystems.
- **`sign-image`** — runs cosign sign + cosign attest CycloneDX/vuln + `actions/attest` (SLSA build provenance) against an already-pushed digest. Designed to be called from the **consumer's own job** so the OIDC-keyless cert identity (`job_workflow_ref`) is the consumer's workflow, not this reusable repo. Verifies cross-job predicate-hash integrity and SBOM-image binding (`syft:image:manifestDigest` on the CycloneDX must equal the digest being attested) before publishing.
- **`manifests`** — app manifests as a Flux OCI artifact. `mode: push` renders kustomize directories (listed in `renders`, or in a repo file via `renders_file`) with images pinned to `tag@digest`, validates them (kubeconform + a `${VAR}` contract check against the nearest `README.md`), runs `flux push artifact` and cosign-signs the digest; `mode: diff` posts a PR report (change summary, Mermaid resource map per render, dyff per changed resource) to the job summary and a sticky comment. Runs in the **consumer's own job**, like `sign-image`, so the artifact's cosign identity is the consumer's workflow and the cluster's `OCIRepository.verify.matchOIDCIdentity` can pin it.
- **`quality-artifact`** — the composite behind `quality-artifact.yml`: writes `summary.json` from a directory of reports, pushes it with the raw reports via ORAS and cosign-signs the digest in the consumer's job.
- **`badges`** — draws SVG status badges locally with badge-maker from a quality `summary.json` plus optional coverage, Lighthouse, ZAP and nightly-status inputs. Used by `pages.yml` (layer `badges`), or inside a repo's own Pages build. See [docs/badges.md](docs/badges.md).
- **`sticky-pr-comment`** — keeps one PR comment per `comment_identifier` (created the first time, updated after), found by a hidden first-line marker; e.g. a preview env's URL comment that the cleanup workflow later marks torn down. Inputs: `github_token`, `comment_identifier`, `comment_content`, optional `pr_number` (outside a pull_request event).
- **`pr-report-section`** — adds one section (status, a table line, a markdown body) to the combined comment `pr-report.yml` renders, as the artifact `pr-report-<id>`.
- **`image-digest-diff`** — the composite behind `image-digest-diff.yml`, for a consumer's own job: reads the PR diff with `gh pr diff`, compares the OS packages, Python packages and image config of each re-pinned image's old and new digest (Python standard library only), scans both with Grype (`grype_scan`, the DB restored from `_scan-image`'s `grype-db-v6-*` cache) for the vulnerabilities fixed and introduced, writes the `report` output and job summary and keeps the sticky comment (deleted when the PR no longer bumps a digest). Other language packages (npm, Go modules) are not listed.
- **`verify-image`** — read-only end-to-end smoke test. Pulls signature + attestation metadata back from the registry and runs `cosign verify`, `cosign verify-attestation --type cyclonedx`, `cosign verify-attestation --type vuln`, `gh attestation verify`, plus a tag → digest resolution check. Useful as a final job in the publishing pipeline so signing/attestation breakage shows up in CI instead of at the consumer's admission controller.

Internal helpers (prefixed `_`) are implementation details of the workflows above and are not part of the public surface: `_build-image-docker`, `_build-image-dotnet`, `_scan-image`, `_grype-summary`, `_format-output`, `_format-detect`, `_push-image-with-signatures`, `_save-image-artifact`, `_load-image-artifact`, `_push-staging-image`, `_choose-image-handoff`, `_resolve-image-handoff`, `_dotnet-add-nuget-source`, `_sticky-pr-comment`, `_unrecognised-failure`, `_pr-report-render`, `_build-summary`, `_coverage-report-section`.

## Typical usage patterns

The diagrams below are the abstract building-block patterns. For **rendered
(Mermaid) diagrams of how real consumer repos wire these up** — `clutterstock`
(full-stack app), `wsh-rtl-sdr` (arm64 base + feeder images), `proxmox`
(infrastructure/GitOps), and the minimal `test-*` examples — see
[docs/consumer-topologies.md](docs/consumer-topologies.md).
For the whole lifecycle on one page, with pull request, main, nightly preview, release and
production plus the test results flowing to the quality artifact and the coverage summary, see
[docs/workflow-map.md](docs/workflow-map.md).

### PR build (Node / .NET / Python)

```
consumer caller workflow  (on: pull_request)
        │
        └─ pr-build.yml
              ├─ detect-changes  (diff vs PR base)
              ├─ node-build      (composite — typecheck + build + lint + coverage)
              ├─ dotnet-build    (composite — restore + build + test + coverage)
              └─ posts ONE combined PR comment with all results
```

### Container PR flow — build → e2e → label-gated push

The image flows between jobs as a workflow artifact (`docker save | gzip`) so the byte-identical content is what gets e2e-tested and later pushed.

```
consumer caller workflow  (on: pull_request)
        │
        ├─ build-and-scan-{docker,dotnet}.yml ───────────┐
        │     ├─ gitversion                              │  outputs:
        │     ├─ _build-image-{docker,dotnet}            │    image_artifact
        │     ├─ _scan-image    (SBOM + Grype SARIF)     │    image_digest
        │     └─ _save-image-artifact                    │    container_image_tags
        │                                                │
        ├─ playwright-e2e.yml   (needs: build) ◀─────────┤
        │     ├─ _load-image-artifact (per image)        │
        │     ├─ docker compose up --wait                │
        │     └─ run Playwright + sticky PR comment      │
        │                                                │
        └─ image-push.yml       (needs: build, e2e;  ◀───┘
                                 if: label / branch)
              ├─ _load-image-artifact
              ├─ verify local digest == build-time digest
              └─ _push-image-with-signatures
                    ├─ docker push (per tag)
                    ├─ actions/attest              ── SLSA v1.0 provenance
                    ├─ cosign sign (keyless OIDC)
                    └─ cosign attest CycloneDX + Grype vuln  (Kyverno-friendly)
```

### Container PR flow, split — registry hand-off, scan next to e2e

A caller's `needs:` waits for every job of a called workflow, so with `build-and-scan-*.yml` e2e can't start until the scan is done. The split flow builds, stages the image in the registry, and scans and tests it in parallel. Every job references the same `repo@digest`.

```
consumer caller workflow  (on: pull_request)
        │
        ├─ build-image-{docker,dotnet}.yml ─────────────┐  outputs:
        │     ├─ gitversion                             │    image  (repo@digest or artifact)
        │     ├─ _build-image-{docker,dotnet}           │    image_digest, container_image_tags
        │     └─ _push-staging-image  (pr-<N>-<sha7>)   │
        │        or _save-image-artifact (fallback)     │
        │                                               │
        ├─ scan-image.yml      (needs: build) ◀─────────┤
        ├─ playwright-e2e.yml  (needs: build) ◀─────────┤   (parallel)
        │                                               │
        └─ image-push.yml      (needs: build, scan, e2e; if: label)
              ├─ imagetools create --prefer-index=false  (registry copy, digest asserted)
              └─ _push-image-with-signatures  (attest + cosign sign/attest, as above)
```

`prune-ghcr.yml` deletes `pr-<N>-*` staging tags once the PR is closed.

### Container release — push to `main` or a `v*` tag

Single job, push-always. Same building blocks as the PR flow, no artifact hop.

```
consumer caller workflow  (on: push to main / v*)
        │
        └─ {docker,dotnet}-container.yml
              ├─ gitversion
              ├─ _build-image-{docker,dotnet}
              │     └─ multi-arch via buildx when platforms = "linux/amd64,linux/arm64"
              ├─ _scan-image    (per-arch SARIF when scan_all_platforms=true)
              └─ _push-image-with-signatures
                    ├─ docker push  /  buildx manifest-list push
                    ├─ actions/attest
                    ├─ cosign sign
                    └─ cosign attest CycloneDX + vuln
```

### Container release — consumer-signed (narrowed OIDC trust scope)

The two flows above sign images from inside this reusable-workflows repo, so the cosign / Sigstore Fulcio cert SAN says `hwinther/reusable-workflows/.github/workflows/...@v1` regardless of who called it. That's fine for "trust anyone using v1" policies but coarse for per-consumer policies.

This pattern moves the signing step into the **consumer's own job** — the `sign-image` composite runs inline in a job the consumer's workflow file owns, so the OIDC token's `job_workflow_ref` claim (and therefore the Fulcio cert's identity SAN) is the consumer repo's workflow ref.

Why a composite, not another reusable workflow: reusable workflows (`uses:` at the job level) own the job they define and so own the OIDC identity. Composite actions (`uses:` at the step level) run inline in whatever job invokes them, so the OIDC token is minted under the calling job's identity. Same code shipped two ways, two different cert SANs.

```
consumer caller workflow  (on: push to main, etc.)
        │
        ├─ build job
        │     uses: build-and-scan-{docker,dotnet}.yml@v1
        │     outputs:
        │       image_artifact, image_digest (image-ID)
        │       sbom_artifact,  grype_artifact
        │       sbom_cyclonedx_sha256, grype_json_sha256   ← cross-job hashes
        │       container_image_tags
        │
        ├─ push job   (needs: build)
        │     uses: image-push.yml@v1
        │     with:                                ← all sign flags off:
        │       cosign_sign_enabled: false             this workflow won't
        │       cosign_supply_chain_attest_enabled: false sign anything;
        │       attest_build_provenance_enabled: false   it just docker pushes
        │     outputs:
        │       pushed_digest (registry MANIFEST digest, ≠ image-ID)
        │
        ├─ sign job   (needs: build, push) ── runs in CONSUMER's repo, with
        │     permissions:                       its own GITHUB_TOKEN/OIDC
        │       id-token: write
        │       attestations: write
        │       packages: write
        │     steps:
        │       - docker login ghcr.io
        │       - download SBOM + Grype artifacts
        │       - uses: hwinther/.../actions/sign-image@v1   ← composite
        │           image_digest: needs.push.outputs.pushed_digest
        │           sbom_cyclonedx_sha256: needs.build.outputs.sbom_cyclonedx_sha256
        │           grype_json_sha256:     needs.build.outputs.grype_json_sha256
        │
        │     internally sign-image will:
        │       1. re-hash the predicate files, abort if ≠ build's hashes
        │       2. parse CycloneDX, abort if syft:image:manifestDigest ≠ image_digest
        │       3. actions/attest @ image_digest
        │       4. cosign sign  tag@image_digest                ← Fulcio SAN =
        │       5. cosign attest --type cyclonedx + --type vuln    consumer's
        │                                                          workflow ref
        │
        └─ verify job (needs: build, push, sign) ── pure read, no OIDC
              uses: hwinther/.../actions/verify-image@v1
              with:
                image_subject:   ghcr.io/<repo>/<name>@<pushed_digest>
                container_tags:  needs.build.outputs.container_image_tags
                cert_identity:   https://github.com/${{ github.workflow_ref }}
              checks:
                - tag → digest resolution per tag (catches tag overwrites)
                - cosign verify  (signature exists, signed by THIS workflow)
                - cosign verify-attestation --type cyclonedx
                - cosign verify-attestation --type vuln
                - gh attestation verify oci://...   (when GHAS available)
```

#### Integrity chain across the four jobs

Every cross-job handoff is pinned by a value carried through job outputs (which travel through the actions service plan, not artifact storage), so the only trust root is GitHub itself:

```
build                   push                       sign                              verify
─────                   ────                       ────                              ──────
docker save             docker load                 verify hashes ─┐                  cosign verify
  ↓                       ↓                         verify SBOM   │                  ─────────────
image-ID  ────────────▶ assert ==  ─┐               binding       │                  pull manifest
                                    │                  ↓          │                    ↓
                                    └▶  docker push ─▶ cosign     │                  digest == subject?
                                          ↓             sign+attest│                    ↓
                                          manifest    @manifest   │                  cosign verify
                                          digest ────────────────▶│                  -attestation
                                                                  │                    ↓
sha256(SBOM)  ─────────────────────────────────────────────────────│──▶ matches?     verify-attestation
sha256(Grype) ─────────────────────────────────────────────────────│──▶ matches?     succeeds = signed
                                                                  │                  predicate intact
SBOM contains      ──────────────────────────────────────────────▶ │
syft:image:                                                       │
manifestDigest ───────────────────────────────────────────────────▶│ matches digest
                                                                  ▼
                                                                cosign attest
                                                                only proceeds if
                                                                ALL above hold
```

What each checkpoint catches:

| Checkpoint | Threat caught |
|---|---|
| **image-ID byte-identity** (push job) | Image artifact swapped between build and push |
| **predicate sha256s** (sign job) | SBOM/Grype JSON swapped between build and sign |
| **SBOM `syft:image:manifestDigest`** (sign job) | Wrong SBOM passed in (build-job bug) — predicate would pass the hash check but describes a different image |
| **cosign signs `tag@digest`** | sha256-hard rebinding to a different image |
| **tag → digest resolution** (verify job) | Tag overwritten in the registry between push and verify |
| **`cosign verify`** (verify job) | Signature not actually published; cert identity drift; downstream verification recipe broken |

#### Trust-scope comparison

```
Reusable signs (existing flow)              Consumer signs (this flow)
──────────────────────────────              ──────────────────────────
Fulcio cert SAN:                            Fulcio cert SAN:
  hwinther/reusable-workflows/                <consumer-org>/<repo>/
    .github/workflows/                          .github/workflows/
    docker-container.yml@refs/tags/v1           release.yml@refs/heads/main

Kyverno verifyImages target:                Kyverno verifyImages target:
  one identity covers any repo                one identity per consumer
  that calls v1                               (per-tenant trust)

Compromise of v1 mints sigs for             Compromise of v1 cannot mint sigs
  every consumer wholesale                    until each consumer pulls
                                              the bad version into their
                                              own workflow
```

### Package publishing fan-out

One shared version across ecosystems; each layer-1 workflow only runs when enabled and (optionally) when its files changed.

```
consumer caller workflow  (on: push to main, etc.)
        │
        └─ package-deploy.yml
              ├─ package-version  (composite — one shared semver/pep440 version)
              ├─ change-detect per ecosystem (optional)
              │
              ├─ npm-deploy.yml    (npm_enabled   & changed)
              ├─ nuget-deploy.yml  (nuget_enabled & changed)
              └─ pypi-deploy.yml   (pypi_enabled  & changed)
                    └─ uploads built sdist+wheel as workflow artifact
                          │
                          ▼
                    consumer's OWN publish job
                    runs pypa/gh-action-pypi-publish
                    (keeps OIDC job_workflow_ref pinned to caller —
                     trusted-publisher binding stays narrow)
```

### Base-image chaining (digest-pinned `FROM`)

`docker-container.yml` exposes the pushed image's digest as a job output; downstream image jobs `FROM` that exact digest via `build_args`, so a base-image rebuild can never silently change what a derived image points at.

```
sdr-base-runtime:   docker-container.yml
        │
        │  outputs.image_digest = sha256:abc…
        ▼
adsbexchange:       docker-container.yml   (needs: sdr-base-runtime)
   with:
     build_args: |
       SDR_BASE_RUNTIME=ghcr.io/<repo>/sdr/sdr-base-wsh@sha256:abc…

   Dockerfile:
     ARG SDR_BASE_RUNTIME
     FROM $SDR_BASE_RUNTIME AS runtime
```

## Versioning

This repository is versioned as a single unit using semantic versioning:

- **Major** version: breaking changes to any reusable workflow or composite action.
- **Minor/Patch** versions: backwards compatible changes (bug fixes, improvements, new non-breaking features).

The current major version for `main` is stored in the `.version-major` file at the repository root.

Consumers should reference workflows and actions from this repository using the **moving major tag** that matches the value in `.version-major`:

- Reusable workflow example:
  - `uses: hwinther/reusable-workflows/.github/workflows/pr-build.yml@v1`
- Composite action example:
  - `uses: hwinther/reusable-workflows/.github/actions/node-build@v1`

When a breaking change is introduced, the major in `.version-major` is incremented (for example from `1` to `2`) and a new `v2.0.0` tag is created along with a moving `v2` tag that points at the latest compatible commit.

### Release and tagging process

- **Non-breaking changes (same major)**:
  - Implement and merge the change to `main`.
  - Optionally run the `Create tag and release` workflow to create a new `vMAJOR.MINOR.PATCH` tag and GitHub Release.
  - Move the moving major tag (for example `v1`) to the latest stable commit.

- **Breaking changes (new major)**:
  - Update `.version-major` to the new major (for example from `1` to `2`).
  - Update any documentation examples that reference the old major tag if needed.
  - Merge the change to `main`.
  - Run the `Create tag and release` workflow to create an initial `vMAJOR.0.0` tag (for example `v2.0.0`).
  - Create or move the moving major tag (for example `v2`) to point at this release commit.

The `Validate version references` workflow runs on pull requests to `main` and ensures that any `uses: hwinther/reusable-workflows/.github/...@vX` references inside `.github/workflows` and `.github/actions` stay compatible with the declared major in `.version-major` and do not use floating refs like `@main` or `@HEAD`.
