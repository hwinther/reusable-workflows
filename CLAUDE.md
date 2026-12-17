# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

A library of **reusable GitHub Actions workflows and composite actions** consumed by other repos as `hwinther/reusable-workflows/.github/workflows/<file>.yml@vMAJOR` or `.../.github/actions/<name>@vMAJOR`. Covers Node, .NET, Docker, GitVersion, npm publish, tag/release, and security scanning (poutine, zizmor). There is no application code to run locally — the "product" is the YAML.

## Versioning model (read this before touching anything)

The whole repo ships under one semver line. The current major lives in `.version-major` (currently `2`). Internal `uses:` references inside this repo must all point at that same major (`@v2`), and floating refs (`@main`, `@HEAD`) are forbidden. This is enforced by `scripts/validate-version-refs.mjs`, run by `.github/workflows/validate-version.yml` on every PR.

> Internal-ref freezing: on `main`, internal refs float at `@v{major}` (`@v2`) for atomic edits. At release, `tag-and-release.yml` rewrites them to the immutable `@vX.Y.Z` being cut, commits on a detached HEAD, and tags that commit (so the tag fully pins all transitive code; `main` stays on `@v{major}`). This means a consumer who pins `@vX.Y.Z` (or a SHA) gets reproducible, tamper-evident runs; `@v{major}` consumers still float across releases. The freeze is `scripts/freeze-internal-refs.mjs`; `scripts/validate-version-refs.mjs --release` proves no floating self-ref survived (run as a pre-tag gate). Rationale, the rejected alternatives, and the **required** tag-immutability setup are in [docs/adr/0001-internal-ref-pinning.md](docs/adr/0001-internal-ref-pinning.md). Tag immutability (immutable releases or a ruleset protecting `v*.*.*`) is load-bearing — without it, `@vX.Y.Z` internal refs are only as good as convention.

- **Non-breaking change**: edit, merge, optionally run the `Create tag and release` workflow. The `v2` floating tag gets moved to the new commit.
- **Breaking change**: bump `.version-major` (e.g. `2` → `3`), sweep internal `uses: …@vN` → `…@vN+1` everywhere in `.github/` (the regex `(hwinther/reusable-workflows/\.github/[^@\s]+)@vN` covers all `uses:` lines), update the `@vN` references in CLAUDE.md and the cosign-verify examples printed in the container/image-push job summaries, then release the new `vN+1.0.0` and create the floating tag.

> v2 (this line) folded in breaking renames: npm scope/registry inputs standardized to `npm_scope` / `npm_registry_url` (no more `scope` / `node_scope` / `node_registry_url`); `npm-deploy.yml`'s `working-directory` input → `working_directory` (and the file was translated from Norwegian to English); `image-push.yml` outputs `pushed_tags`/`pushed_digest` → `container_image_tags`/`image_digest`; and `grype_fail_build` changed from a boolean to the string enum `auto|always|never` (see the grype convention below).

`tag-and-release.yml` in `auto` mode bumps from the latest `vX.Y.Z` tag by the Conventional Commits since it: **patch** when every commit's type is in `patch_types` (default `fix,chore,ci,build,docs,test,style`; `feat`, `refactor` and `perf` give minor, since a refactor or perf change can introduce bugs), otherwise **minor** (patch reset to `0`; a breaking change or a non-conventional subject also gives minor, major stays manual). It force-pushes the floating `vX.Y` and `vX` tags.

## Local commands

```bash
# Validate that every internal `uses: hwinther/reusable-workflows/...@vN` matches .version-major
node ./scripts/validate-version-refs.mjs

# Dry-run the release-time internal-ref freeze against a throwaway copy (don't mutate the
# working tree), then prove no floating self-ref survives. tag-and-release.yml does this
# automatically at release; this is for local testing only.
tmp=$(mktemp -d); cp -r .github .version-major "$tmp/"
node ./scripts/freeze-internal-refs.mjs --root "$tmp" --tag v2.0.0
(cd "$tmp" && node "$OLDPWD/scripts/validate-version-refs.mjs" --release); rm -rf "$tmp"
```

```bash
# Script tests (all three run in validate-version.yml on every PR). Each exits non-zero on failure.
bash scripts/format.test.sh         # _format-output/scripts/format.sh — golden-file cases in scripts/format.test/cases/<name>/
bash scripts/grype-summary.test.sh  # _grype-summary/scripts/parse.sh against sample SARIF in scripts/grype-summary.test/
bash scripts/manifests.test.sh      # manifests/ scripts; stubs kubeconform + dyff, needs kubectl, helm, python3, yq
bash scripts/badges.test.sh         # badges/ renderer against sample quality summaries; needs node + npm
bash scripts/pages-site.test.sh     # _pages-site/scripts/assemble.sh: layers, badge merge, carry-forward via file://

# Workflow lint (same as lint-workflows.yml)
yamllint -c .yamllint.yml .github
actionlint
```

To add a `format.sh` case, create `scripts/format.test/cases/<name>/` with `env.sh` (must set `FORMAT`), input files (`errors`/`warnings`/`eslint.json`) and `expected.md` (+ optional `expected.stdout`/`expected.outputs`); the header of `format.test.sh` documents the contract. Test work dirs live in the gitignored `.test-work/` under the repo, not `/tmp` — native Windows binaries under MSYS can't read `/tmp`.

Beyond these script tests, the workflows themselves are only exercised in consumer repos. Prettier config (`.prettierrc`) is set up for JSON only.

## Repository layout

- `.github/actions/` — composite actions (the building blocks):
  - `node-build/` — npm install, `typecheck`, `build`, `lint:ci` (eslint --format json), `coverage:ci`. Parses output into GitHub annotations and a single combined PR-comment markdown blob exposed as the `pr-comment` output.
  - `dotnet-build/` — `dotnet restore --locked-mode`, `dotnet build -c Release`, `dotnet test` with Microsoft.Testing.Platform + coverlet + xunit trx, ReportGenerator coverage. Same PR-comment pattern.
  - `gitversion/` — runs GitVersion and emits `version`, `is_alpha`, container `deploy_tag` / `container_image_tags` / `image_tags`. Behaviour branches on whether `github.ref_name` is `main`, a `v*` tag, or anything else (alpha/prerelease).
  - `_format-output/` — **internal** helper (leading `_` signals not part of the public surface). Takes pre-extracted error/warning lines (or an ESLint JSON report) and emits the GitHub annotations + structured markdown that `node-build` and `dotnet-build` concatenate into their PR comment. Lives next to the actions that use it so the runner fetches its `scripts/format.sh` automatically when the parent action resolves — no extra `actions/checkout` of this repo is needed.
  - `_grype-summary/` — **internal**. Renders Grype SARIF findings as a job-summary table and as a sticky PR comment. Used by `_scan-image`.
  - `sticky-pr-comment/` — **public** wrapper around `_sticky-pr-comment` for consumers (same inputs, same marker); consumers use it instead of a third-party sticky-comment action.
  - `_sticky-pr-comment/` — **internal**. Create-or-update one PR comment per identifier via `gh api`, found by its first-line marker `<!-- sticky-pr-comment: <id> -->`. Changing the marker format orphans existing comments (open PRs get a second one), so don't change it casually.
  - `_build-image-docker/`, `_build-image-dotnet/` — **internal**. Build a container locally (`buildx --load` for Docker; `dotnet publish -t:PublishContainer` to archive then `docker load` for .NET) and return the loaded ref.
  - `_scan-image/` — **internal**. Generates SPDX (always) and CycloneDX (when supply-chain attestation is on) SBOMs, runs Grype, uploads SARIF, and produces the Grype JSON used as a cosign-vuln attestation predicate.
  - `_save-image-artifact/`, `_load-image-artifact/` — **internal**. `docker save | gzip` to a workflow artifact and the inverse — used to ship a built image between jobs (build → e2e → push) byte-identically without round-tripping through a registry.
  - `_push-image-with-signatures/` — **internal**. `docker tag` + `docker push` per tag, then `actions/attest` (SLSA build provenance), cosign keyless sign, and (when supply-chain attestation is on) cosign CycloneDX + vuln attestations. Used by `docker-container.yml`, `dotnet-container.yml`, and `image-push.yml`.
  - `sign-image/` — **public**. The signing/attestation half of `_push-image-with-signatures` as a standalone composite a consumer runs in its OWN job AFTER an already-pushed digest. Because a composite runs inline in the caller's job, the OIDC token carries the **consumer's** `job_workflow_ref`, so cosign/attest signatures bind to the consumer's workflow identity — not this repo's. This is the canonical way to get per-consumer signature identities (see "Image signing strategy" below). Accepts the predicate files directly (`sbom_cyclonedx_path`/`grype_json_path`, for in-job callers) or downloads them itself from `sbom_artifact_name`/`grype_artifact_name`; resolves `image_digest` from the first `container_tags` entry when left empty. Keeps the cross-job sha256 + SBOM-binding integrity checks.
  - `manifests/` — **public**, two modes. `push`: `scripts/render-all.sh` renders each `renders` entry (`<out-path>=<deploy-dir>[,<component>]`, or `<out-path>=helm:<chart-dir>[,<values-file>...]` for a Helm chart via `render-helm.sh`; or the lines of `renders_file`, a repo file such as `.github/manifest-renders.txt` so one workflow serves every repo) via `render-manifests.sh` (pins `images` with a kustomize overlay, fails on an undocumented `${VAR}` without a default), kubeconform-validates, then `flux push artifact` + `cosign sign`. `diff`: renders head (validated) and the PR base (best effort, with this action's scripts), then `manifest-report.py` builds one sticky comment for all renders. Inline in the caller's job on purpose (cosign identity = consumer workflow, same reasoning as `sign-image`). Self-contained (no internal `uses:`), so a consumer can test it by SHA before a release. Uses the cosign-installer default (cosign v3): Flux `OCIRepository` verification works with it, unlike the Kyverno image path that keeps container signing on v2.4.3. The report map wires HTTPRoute/Ingress → Service → workload → ServiceAccount/ConfigMap/Secret, ExternalSecret → SecretStore → ServiceAccount (a Secret an ExternalSecret creates resolves to it) and ASO FederatedIdentityCredential → ServiceAccount, and ignores `helm.sh/chart`. An unchanged render's map is folded under `map: all`. A changed resource names what changed in it (`change_areas()`: image, env, probes, resources, securityContext, volumes, scheduling, … grouped from the changed paths, named list items matched by name; else the field under `spec`, else the top-level field) on its map node (3 + "+N") and in its dyff summary line. `image_sources` (`<image>=<path>[,<path>...]`, or `image_sources_file`, where a missing file means none) diffs the files an image is built from between the base and head checkouts: the `FROM` per Dockerfile stage (global ARG defaults substituted) in an "Image sources" table plus a diff per file, and workloads running that image get the `rebuilt` status ("image source changed", blue) although their render is identical. Tests: `scripts/manifests.test.sh` (stubs kubeconform and dyff; needs helm for the chart cases).
  - `image-digest-diff/` — **public**. Reads the PR diff, pairs each removed `<image>@sha256:` with the added one for the same repository and file, pulls both manifests anonymously (or with `registry_token` for `registry_auth_host`), reads the apk/dpkg database and the Python `*.dist-info/METADATA` / `*.egg-info/PKG-INFO` headers from the layers (whiteouts applied, also of whole directories) and reports package and config changes in a sticky comment. With `grype_scan` (default on) it also runs Grype on both images (`registry:` source, `--list-scan-refs` picks those under 2 GiB) and adds the findings fixed and introduced; it restores the Grype DB cache but never saves it. `scripts/image_digest_diff.py` is standard-library Python; tests: `scripts/image-digest-diff.test.sh` (offline). Wrapped by `image-digest-diff.yml`.
  - `_compose-image-tags/` — **internal**. Builds the comma-separated push-tag list from gitversion tags (optionally `tag_suffix`'d) plus `additional_tags`. Extracted from the formerly-duplicated "Compose final container tags" step; called by `docker-container.yml`, `build-and-scan-docker.yml`, and `dotnet-container.yml` (each passes only the dimensions it uses).
  - `_choose-image-handoff/`, `_push-staging-image/`, `_resolve-image-handoff/` — **internal**, the split-pipeline hand-off (see "PR-time container e2e" below): choose staging-ref vs artifact, push the `pr-<N>-<sha7>` staging tag, and turn either form back into a usable local ref.
  - Other public composites: `python-build/` (ruff/mypy/pytest/build, same PR-comment pattern as node/dotnet-build), `go-build/` (gofmt/vet/build/test with gotestsum JUnit + Cobertura, same pattern), `verify-image/` (read-only check that a pushed image is signed/attested), `quality-artifact/` (signed OCI `quality:<tag>` artifact of test/coverage/scan reports — see `docs/quality-artifact.md`), `badges/` (SVG status badges from a quality `summary.json` and other reports, rendered locally with badge-maker via `npm ci` in `scripts/`; tests: `scripts/badges.test.sh` — see `docs/badges.md`), `package-version/` (version from latest `vX.Y.Z` tag + commit count), `otel-slow-spans/` (slow-call report from an OTLP/JSON trace file). `_prune-package-versions/` is shared by `prune-npm.yml`/`prune-nuget.yml`.
- `.github/workflows/` — reusable workflows (`on: workflow_call`) that compose the actions:
  - `pr-build.yml` — one entry-point for PR builds. Runs a `detect-changes` job comparing against the PR base (or `origin/main` on push), then conditionally runs `node-build`, `dotnet-build`, `python-build` and/or `go-build` plus optional ReSharper InspectCode and TODO commenter. `semgrep_enabled` (default `true`, opt-out) runs a Semgrep CE job (pip-installed, no account, `--metrics=off`) on PRs: `--baseline-commit` on the PR base so only new findings count, a PR-report section or sticky comment, and a failure at `semgrep_fail_severity`. It cannot upload SARIF to Code Scanning: that needs `security-events: write`, which callers of pr-build do not grant, and a job asking for more than the caller grants fails the whole workflow at startup.
  - `docker-container.yml` / `dotnet-container.yml` — gitversion → build → SBOM (Anchore) → Grype scan → push to GHCR → Cosign keyless sign → Cosign CycloneDX + vuln attestations → GitHub build provenance attestation. **Single-job, push-always.** Used for `main` and tag pushes.
  - `build-and-scan-docker.yml` / `build-and-scan-dotnet.yml` — same build + SBOM + Grype gate as the container workflows but **without push**. Uploads the loaded image as a workflow artifact (plus SBOM and Grype JSON as separate artifacts) so a downstream e2e job and an optional `image-push.yml` can use the byte-identical content. Used in PR flows that need an e2e gate before any registry write.
  - `playwright-e2e.yml` — downloads image artifacts produced by `build-and-scan-*.yml`, `docker load`s them, runs Playwright via `docker compose up --wait`, posts a sticky PR comment summarising results, uploads the Playwright HTML report + traces + compose logs (and optionally a coverage artifact). Caller passes a JSON map of compose env-var names to artifact names.
  - `e2e-coverage-summary.yml` — unit + e2e line coverage: `wshno-coverage-summary` from `@wshno/playwright-config` (the version in the e2e suite's lock file, 0.5.0+) merges `quality-node`'s Cobertura (or a `unit_coverage_command` run when the run has no unit job, e.g. on PRs) with `playwright-e2e.yml`'s `e2e-coverage` artifact; job summary + sticky PR comment, output `combined_pct`.
  - `image-push.yml` — downloads the image artifact from `build-and-scan-*.yml`, asserts byte-identity with the build-time digest, then runs `_push-image-with-signatures`. Caller is responsible for the `if:` gate (PR label, branch, etc.).
  - `build-image-docker.yml` / `build-image-dotnet.yml` + `scan-image.yml` — the **split** PR pipeline: build only, then scan in its own workflow so it runs in parallel with e2e (a caller's `needs:` waits for every job of a called workflow). Output `image` is either a staging `repo@digest` or an artifact name; `scan-image.yml`, `playwright-e2e.yml` and `image-push.yml` accept both.
  - `npm-deploy.yml` — publishes to GitHub Packages; uses `--tag alpha` when `is_alpha=true`.
  - Also: `nuget-deploy.yml`, `pypi-deploy.yml` (builds only; caller publishes via OIDC), `package-deploy.yml` (layer-2 fan-out over the per-ecosystem deploys with one shared version), `prune-{ghcr,npm,nuget}.yml`, `gitops-preview-{upsert,teardown}.yml` (per-PR overlays in a GitOps repo), `quality-artifact.yml`, `pages.yml` (Pages site from `badges`/`dir:`/`artifact:` layers; `_pages-site/` assembles it and carries forward unmentioned layers via `site-manifest.json` — see `docs/pages.md`). Each file's header comment explains its contract.
  - `nightly-preview-e2e.yml` — resolve (`manifests:main` digest + runner image from the e2e lock file) → clear the leftover `nightly` overlay and wait for the host to go → `gitops-preview-upsert.yml` → `playwright-e2e.yml` against `https://<host>` → teardown → one issue labelled `nightly-preview` while scheduled runs fail. Caller owns the cron and passes the GitOps App and e2e-user secrets.
  - `gitversion.yml` — thin reusable wrapper around the `gitversion` composite action.
  - `tag-and-release.yml` — manual or workflow_call; creates `vX.Y.Z` tag (+ floating `vX.Y` and `vX` when `floating_tags=true`) and a GitHub Release. Refuses to tag if there are no commits since the latest semver tag.
  - `validate-version.yml` — runs the version-refs validator on PRs.
  - `dependabot-update-dotnet-lockfiles.yml` — for `pull_request_target` triggers; on dependabot PRs that carry a configurable label (default `update-dotnet-lockfiles`), runs `dotnet restore` (every tracked `.sln`/`.slnx` when `solution_path`/`solution_name` are empty, so one caller fits every repo) to refresh `packages.lock.json` files and pushes the result back to the PR branch with a GitHub App token (`app_client_id` + secret `app_private_key`, `environment` input for a main-only environment secret; `pull_request_target` runs on the base branch so the policy admits it) or the `WORKFLOW_TOKEN` PAT. Caller owns the `pull_request_target` trigger; the job-level `if:` does the dependabot/label gating.
  - `format-and-create-pr.yml` — `workflow_dispatch`-style multi-formatter helper. Three modes, each a separate job gated by `inputs.mode`:
    - `cleanupcode` — runs `jb cleanupcode` against a .NET solution and opens a PR.
    - `ruff-format` — runs `ruff format <target_path>` against a Python tree (installs Ruff via `pip install ruff[==<ruff_version>]` after `actions/setup-python`) and opens a PR. Branch prefix `ruff/format-` so merged PRs are visually distinct from ReSharper ones.
    - `blame-ignore-revs` — formatter-agnostic. After a formatter PR has merged to the default branch, scans history for commits matching the caller-supplied `commit_subject` and appends their full SHAs to `.git-blame-ignore-revs`, opening a PR. Caller runs this once per formatter (with that formatter's `commit_subject`) — single-subject per run by design. Branch prefix is `jb/blame-ignore-revs-` (legacy — predates the ruff-format mode; kept to avoid churning consumer-side branch-protection patterns).
    Caller owns the `workflow_dispatch` trigger and the `mode` choice input. Uses the auto `GITHUB_TOKEN` for branch push and PR creation.
  - `stryker.yml` — runs Stryker mutation testing for .NET (`dotnet stryker`, off by default — MTP/dotnet-stryker 4.14.0 hangs) and/or Node (`npm run stryker`, on by default), each gated by an input flag and uploading its report as a workflow artifact. Caller owns the trigger; concurrency lives caller-side.
  - `poutine.yml`, `zizmor.yml` — Actions-targeted SAST that uploads SARIF to Code Scanning.
  - `lint-workflows.yml` — **self-running on this repo** (not reusable). Runs `actionlint` (Actions schema/expressions/contexts + shellcheck on `run:` blocks) and `yamllint` (rules in `.yamllint.yml`) over `.github/`; on PRs it keeps a sticky comment (via the internal `_sticky-pr-comment` composite, referenced as `./.github/actions/_sticky-pr-comment` since this workflow runs on this repo and `@v2` may not contain it yet; not the `$/…` form zizmor suggests, which actionlint can't parse yet) in sync and writes a job summary when issues are found, and fails the check on any issue. shellcheck gates at `--severity=warning` (info/style like SC2086 don't fail); actionlint `-ignore`s the `needs.<job>.result` false-positive on reusable-workflow jobs. Run locally with `yamllint -c .yamllint.yml .github` and `actionlint`.
  - `type-label.yml` + `.github/release.yml` — **self-running on this repo**, hand copies of the wshno/devops synced files (this repo is deliberately outside the devops settings sync). `type-label.yml` labels each PR from its Conventional Commits title (feature, bug, refactor, ci, ...) and `release.yml` groups the generated release notes by those labels. Unlike the synced copy it triggers on `pull_request`, not `pull_request_target`, because GitHub blocks the latter in public repos without an Actions policy; fork PRs are therefore not labelled. Keep both in step with devops `settings-sync/files/` by hand.

## Where shared scripts can live (and where they can't)

The runner-execution context for a reusable workflow called from a consumer repo is the **caller's** repo, not this one — so any `actions/checkout` in our workflows clones the consumer. That means top-level `scripts/` here (e.g. `validate-version-refs.mjs`) is only reachable from workflows that run *on this repo's own PRs* (like `validate-version.yml`, which checks out this repo).

When a composite action is referenced via `uses: hwinther/reusable-workflows/.github/actions/<name>@v2`, the runner resolves it and downloads the action's **whole directory** — including any sibling files. Inside that action's bash `run:` blocks, `$GITHUB_ACTION_PATH` points at that directory, so an action can ship its own `scripts/foo.sh` and call `bash "$GITHUB_ACTION_PATH/scripts/foo.sh"`.

If two actions need to share the same script, the way to do it is a third internal composite action (e.g. `_format-output/`) that both call via `uses:`. That's how the runner is willing to deliver one set of files to multiple action consumers without an extra checkout. The same trick is used by `_dotnet-add-nuget-source/` — a one-step composite that runs the `dotnet nuget remove → dotnet nuget add source` pair via `env:`-redirected shell, used by `dotnet-build`, `_build-image-dotnet`, `stryker.yml`, `format-and-create-pr.yml`, and `dependabot-update-dotnet-lockfiles.yml` so all five callers stay in sync.

## Conventions to follow when editing workflows/actions

- **Pin every third-party action to a commit SHA with a `# vX.Y.Z` comment.** Dependabot (`.github/dependabot.yml`) is configured to update both `/` and `/.github/actions/*` weekly; keep the comment format intact so it can update cleanly.
- **Internal `uses:` refs use the major floating tag**, e.g. `uses: hwinther/reusable-workflows/.github/actions/node-build@v2`. The validator will fail PRs that use `@main`, `@HEAD`, or a different major.
- **`grype_fail_build` is a mode string, not a boolean.** Container/build-and-scan workflows accept `auto` (default — fail on every event except `pull_request`, which gets report/SARIF only), `always`, or `never`. The workflow resolves the effective boolean with `inputs.grype_fail_build == 'always' || (inputs.grype_fail_build == 'auto' && github.event_name != 'pull_request')` and passes that to `_scan-image`. Don't reintroduce a boolean or a consumer-side `github.event_name` conditional — `auto` is the lever consumers should reach for.
- **Pass user-supplied shell input via `env:`, never template-expanded into `run:`.** The `extra_command` inputs on `node-build`/`dotnet-build`/`python-build` are routed through `env: EXTRA_COMMAND:` and executed as `bash -c "$EXTRA_COMMAND"` (zizmor code-injection clean). When substituting inputs into `sed` replacement text, escape `\`, `&`, and the delimiter first (see the `sed_escape` helper in `gitops-preview-upsert.yml`).
- **`persist-credentials: false` on every `actions/checkout`** unless a later step in the same job needs to `git push` (then set it explicitly, as `gitversion/action.yml` does via the `persist_checkout_credentials` input). This is required for zizmor to pass.
- **Bash steps must `set +e` around the tool invocation, capture exit code, then act on it.** The node-build/dotnet-build actions deliberately don't fail fast — they collect typecheck/build/lint/test output into per-step markdown files in `$TEMP_DIR`, emit `::error file=…,line=…::` annotations, and combine everything into one `pr-comment` output before failing the step. Preserve this pattern when adding new checks.
- **Don't pass user-controlled values directly into shell `run:` blocks** without the `# zizmor: ignore[template-injection]` justification or routing through `env:`. See `docker-container.yml` for the established pattern of using `env:` for repo-controlled inputs and the `# zizmor: ignore` comment only for `inputs.*` that are paths/names.
- All workflow names and descriptions are in **English** (v1.55.0 translated the holdovers in `gitversion.yml`, `tag-and-release.yml`, and a handful of dotnet input descriptions). Keep new strings in English to match.
- Container signing and the CycloneDX/vuln attestations stay on cosign `v2.4.3` (legacy `sha256-….att` / `.sig` tags), because the legacy Kyverno `ClusterPolicy` `verifyImages` only reads that path. The same two attestations are ALSO published as cosign `v3` Sigstore bundles (OCI referrers) by `_push-image-with-signatures` and `sign-image`: Kyverno's CEL `ImageValidatingPolicy` (the successor, since Kyverno 1.20 removes ClusterPolicy) reads only bundle referrers once an image has any, and the `actions/attest` SLSA bundle is one. Drop the v2 attest step once no cluster runs the legacy SBOM/vuln ClusterPolicies; the v2 `cosign sign` can go when nothing verifies `.sig` (the ddnsadmin ImageValidatingPolicy does, through the legacy path, since that image has no bundles).
- `pr-build.yml` declares its own `concurrency:` block with `cancel-in-progress` for PR events, but that scopes only the inner reusable-workflow run. Consumers should also add `concurrency:` on their **caller** workflow if they want superseded runs cancelled at their level too — group keys like `${{ github.workflow }}-${{ github.ref }}` are typical.

## Private package registries (npm + NuGet)

All workflows and actions that install npm or NuGet packages accept optional inputs/secrets for private feeds. **Defaults preserve GitHub Packages behaviour**: leave the `*_auth_token` secret unset and the action falls back to `secrets.GITHUB_TOKEN`. Override only when targeting a non-GitHub feed.

### Runner-side npm

`node-build` (composite) accepts `npm_registry_url` (default `https://npm.pkg.github.com`), `npm_auth_token` (default empty → falls back to `github_token`), and `npm_scope`. `playwright-e2e.yml`, `pr-build.yml`, `npm-deploy.yml`, `package-deploy.yml`, and `stryker.yml` all surface the npm registry/scope as `npm_registry_url` / `npm_scope` inputs and an `npm_auth_token` secret — the names are uniform across the surface as of v2 (the old `scope` / `node_scope` / `node_registry_url` spellings are gone). The token resolves via `${{ secrets.npm_auth_token != '' && secrets.npm_auth_token || secrets.GITHUB_TOKEN }}` so unset means "use GITHUB_TOKEN."

### Runner-side NuGet

`dotnet-build` (composite) accepts `primary_nuget_source`, `extra_nuget_source`, `extra_nuget_source_name`, `extra_nuget_source_username` (default `az`), and `nuget_auth_token` (falls back to `github_token`). `pr-build.yml` exposes all five as `dotnet_*` inputs and an `nuget_auth_token` secret. The "Add extra NuGet source" step uses `env:` redirection (zizmor-clean) and runs `dotnet nuget add source --username $USER --password $TOKEN --store-password-in-clear-text`; `nuget.config` is restored or removed after restore so credentials don't leak.

### Container-side NuGet (`_build-image-dotnet`)

Same input names as `dotnet-build`. `build-and-scan-dotnet.yml` and `dotnet-container.yml` surface them as workflow inputs (`primary_nuget_source`, `extra_nuget_source*`) and a `nuget_auth_token` secret. The action wires `setup-dotnet` `source-url` + `NUGET_AUTH_TOKEN`, runs the same `dotnet nuget add source` step before `dotnet restore`, and cleans `nuget.config` after.

### Container-side npm (`_build-image-docker` + `_push-image-with-signatures`)

Uses BuildKit secret mounts, **not** build-args (build-args leak via `docker history`/manifest layers; secrets don't). When `npm_auth_token` is set on the action, it's exposed via `secrets: npm_auth_token=<value>` to `docker/build-push-action`. Consumer Dockerfile contract:

```dockerfile
ARG NPM_REGISTRY_HOST=npm.pkg.github.com
RUN --mount=type=secret,id=npm_auth_token,target=/run/secrets/npm_auth_token,required=true \
    printf "//%s/:_authToken=%s\n" "$NPM_REGISTRY_HOST" "$(cat /run/secrets/npm_auth_token)" > /tmp/.npmrc \
    && cd /app && npm ci --userconfig /tmp/.npmrc \
    && rm /tmp/.npmrc
```

`build-and-scan-docker.yml` and `docker-container.yml` declare `npm_auth_token` as a workflow secret. On the multi-arch path, `docker-container.yml` passes the secret to both `_build-image-docker` (single-arch scan build) and `_push-image-with-signatures` (manifest-list build) so the same secret flows to every build invocation.

### Publish workflows

`npm-deploy.yml` accepts `npm_registry_url` (default GitHub Packages) and an optional `npm_auth_token` secret used as `NODE_AUTH_TOKEN` for both `npm ci` and `npm publish`. `nuget-deploy.yml` was already feed-aware: `package_source_url` (defaults to the calling owner's GH Packages feed) plus the optional `packages_pat` secret. `package-deploy.yml` (the layer-2 fanout) surfaces both as `npm_registry_url` / `nuget_package_source_url` inputs and `npm_auth_token` / `packages_pat` secrets, and forwards them explicitly to its child workflows (no `secrets: inherit`).

### Quality / maintenance workflows

`stryker.yml`, `format-and-create-pr.yml` (when `mode: cleanupcode`), and `dependabot-update-dotnet-lockfiles.yml` all run `dotnet restore` against the consumer's solution and accept the same four NuGet inputs (`primary_nuget_source`, `extra_nuget_source*`) plus the optional `nuget_auth_token` secret. Each uses `_dotnet-add-nuget-source` as its "add extra source" step. `stryker.yml` additionally accepts `npm_registry_url` / `npm_scope` inputs and an `npm_auth_token` secret for its `node-stryker` job.

Caveat for `format-and-create-pr.yml`: the .NET/NuGet inputs (`solution_path`, `solution_name`, `dotnet_version`, `primary_nuget_source`, `extra_nuget_source*`, `nuget_auth_token`) and the `dotnet tool install JetBrains.ReSharper.GlobalTools` step apply only to `mode: cleanupcode`. The `mode: ruff-format` job consults a separate set of inputs (`python_version`, `ruff_version`, `target_path`) and installs Ruff via `pip` after `actions/setup-python` — no .NET toolchain is touched. The `mode: blame-ignore-revs` job is formatter-agnostic and only needs `commit_subject`. Still relevant when `mode: cleanupcode`: `dotnet tool install JetBrains.ReSharper.GlobalTools --global` resolves from nuget.org, so if `primary_nuget_source` redirects to a feed that doesn't upstream nuget.org the tool install breaks — point primary at a feed that proxies nuget.org or leave it empty.

### Token convention

`*_auth_token` secrets are always optional. Unset → fall back to `GITHUB_TOKEN` (the canonical GitHub Packages flow). Set explicitly → use that token verbatim. This means existing GHCR/GitHub-Packages consumers don't need to change anything; only consumers targeting Azure Artifacts, MyGet, Verdaccio, etc. need to declare the secret on their caller workflow.

## GitVersion behavior

`GitVersion.yml` uses the `GitHubFlow/v1` workflow (mainline = `main`). The `gitversion` composite action's branching logic:

- On `main` → `version = MajorMinorPatch`, `is_alpha = false`, container tags `latest` + `MajorMinorPatch`.
- On a `v*` tag → same as main but no `latest` tag.
- Anywhere else (feature/PR branches) → `version = SemVer` (with prerelease suffix), `is_alpha = true`, container tag is the prerelease semver.

`is_alpha` is a **string** (`'true'`/`'false'`) because reusable-workflow outputs round-trip as strings.

## Image signing strategy (in-workflow vs consumer-side)

cosign keyless signing binds the signature to the OIDC token's `job_workflow_ref`. That ref depends on *where the signing step runs*, and the two contexts differ:

- **In-workflow signing** (default): `docker-container.yml` / `dotnet-container.yml` / `image-push.yml` sign via `_push-image-with-signatures` *inside the reusable workflow*. A reusable workflow's OIDC token carries **this repo's** ref (`hwinther/reusable-workflows/.github/workflows/docker-container.yml@refs/tags/v2`). So every consumer's images are signed under the same shared identity. Fine when you trust "built by the reusable-workflows pipeline" as the assertion; the job summaries print the exact `cosign verify` command.
- **Consumer-side signing** (per-consumer identity): set `cosign_sign_enabled: false` (and usually `attest_build_provenance_enabled: false`) on the build workflow, leave `cosign_supply_chain_attest_enabled: true` so the SBOM/Grype predicates are still generated and uploaded, then run a job in the **consumer repo** that calls the `sign-image` **composite**. Because a composite runs inline in the caller's job, its OIDC token carries the **consumer's** ref (`hwinther/<consumer>/.github/workflows/<file>.yml@…`), so signatures/attestations bind to the consumer's identity — which is what Kyverno/cosign policies that pin per-consumer identities need. wsh-rtl-sdr's `build-sdr-images.yml` (sdr-base-sign / sdr-build-sign) is the reference consumer.

Keep `sign-image` **centralized here** (pinned by consumers to a commit SHA), not vendored into each consumer: the composite already inherits the consumer's identity, so copying it around buys nothing. The consumer-side job stays small — `docker login`, then `sign-image` with `container_tags` + `sbom_artifact_name`/`grype_artifact_name`; `sign-image` resolves the digest from the registry and downloads the predicate artifacts itself (the job needs `id-token: write`, `packages: write`, `attestations: write`, `actions: read`). Cross-matrix base-image **digest pinning** (a derived image `FROM` a matrixed base by floating tag) is still a consumer concern — `sign-image` resolving its own entry's digest does not pin what a *derived* image's `FROM` points at.

## PR-time container e2e and label-gated push

There are three parallel container flows in this repo:

| Trigger | Workflow(s) | Behaviour |
|---|---|---|
| Push to `main`, push to `v*` tag | `docker-container.yml` / `dotnet-container.yml` | Single job: build → scan → **push** → sign → attest. Always pushes. |
| Pull request | `build-and-scan-{docker,dotnet}.yml` → `playwright-e2e.yml` → `image-push.yml` | Three composable workflows. Build + scan **without push**, transfer the image to e2e via a workflow artifact, run Playwright against the loaded image, and (gated by an `if:` on the consumer side, e.g. PR label) push the byte-identical image afterwards. |
| Pull request (split) | `build-image-{docker,dotnet}.yml` → (`scan-image.yml` ∥ `playwright-e2e.yml`) → `image-push.yml` | Build only; scan runs next to e2e instead of before it. Same-repo, non-Dependabot PRs push a staging tag `pr-<N>-<sha7>[-suffix]` and hand on `repo@digest` (scan/e2e/push all pull that digest; `image-push.yml` copies it to the final tags and asserts the digest unchanged). Dependabot, fork and non-PR runs fall back to the workflow artifact. Callers grant `packages: write`. |

All three flows go through the same composite-action building blocks (`_build-image-{docker,dotnet}`, `_scan-image`, `_push-image-with-signatures`) so the produced image and its supply-chain artefacts are equivalent. The artifact-based PR flow adds `_save-image-artifact` (after build) and `_load-image-artifact` (in e2e and push) for byte-identical inter-job transfer; `image-push.yml` asserts the loaded local digest matches the digest captured at build time before pushing. The split flow adds `_choose-image-handoff` / `_push-staging-image` / `_resolve-image-handoff` for the staging-ref hand-off (artifact fallback reuses the save/load pair).

### Consumer wrapper shape (~30 lines for a single image)

```yaml
name: "PR build, scan, e2e, deploy-feature"
on:
  pull_request:
  push:
    branches: [main]

jobs:
  api:
    uses: hwinther/reusable-workflows/.github/workflows/build-and-scan-dotnet.yml@v2
    permissions: { contents: read, packages: read, security-events: write, pull-requests: write }
    with:
      dotnet_version: 10.0.x
      solution_path: backend
      solution_file: ClutterStock.slnx
      project_file: src/Api/Api.csproj
      container_registry: ghcr.io
      container_image_name_postfix: api

  e2e:
    needs: [api]
    uses: hwinther/reusable-workflows/.github/workflows/playwright-e2e.yml@v2
    secrets: inherit
    with:
      compose_file: docker-compose.e2e.yml
      playwright_working_directory: frontend
      image_artifacts_json: |
        {"API_IMAGE":"${{ needs.api.outputs.image_artifact }}"}

  push-api:
    needs: [api, e2e]
    if: contains(github.event.pull_request.labels.*.name, 'deploy-feature')
    uses: hwinther/reusable-workflows/.github/workflows/image-push.yml@v2
    permissions: { contents: read, packages: write, id-token: write, attestations: write, actions: read }
    with:
      container_image_name_postfix: api
      artifact_name: ${{ needs.api.outputs.image_artifact }}
      container_image_tags: ${{ needs.api.outputs.container_image_tags }}
      image_digest: ${{ needs.api.outputs.image_digest }}
      version: ${{ needs.api.outputs.version }}
      sbom_artifact_name: ${{ needs.api.outputs.sbom_artifact }}
      grype_artifact_name: ${{ needs.api.outputs.grype_artifact }}
```

Multi-image setups duplicate the `api`-style `build-and-scan-*.yml` job per image, pass each `image_artifact` into `image_artifacts_json` for the e2e job, and add a label-gated `push-*` job per image — pattern is repetitive but each block is local to one image.

The compose file (e.g. `docker-compose.e2e.yml`) lives in the consumer repo and references images by env var (`image: ${API_IMAGE}`); `playwright-e2e.yml` writes those env vars after `docker load` and before `docker compose up --wait`. External services (Postgres, Redis, …) are pulled from their public registries; only the application images come from the artifact pipe.

### Why artifact-based image transfer

The PR flow never pushes a feature-branch image until the e2e gate passes **and** the consumer's `if:` allows it. `_save-image-artifact` runs `docker save | gzip` on the loaded image after build + scan and uploads it as a workflow artifact; `_load-image-artifact` downloads + `docker load`s it later. The local content digest (`docker inspect --format='{{.Id}}'`) is captured at save time and re-checked at load time so a tampered or rebuilt artifact is rejected before push. Typical artifact sizes are ~150–500 MB per image; well within GitHub's 10 GB per-artifact ceiling but worth keeping `artifact_retention_days` low (default `1`).

## Multi-arch builds and base-image chaining

`docker-container.yml` supports multi-arch via three inputs (all default to single-arch / today's behaviour):

- `platforms` (default `linux/amd64`) — comma-separated buildx platforms. Single value keeps the fast `docker tag`/`docker push` path; multiple values trigger QEMU + a `docker/build-push-action` push that assembles a manifest list. BuildKit cache from the prior single-arch scan build makes the native arch's contribution cheap.
- `scan_all_platforms` (default `false`) — when true, build each non-native arch separately with `--load` under QEMU and run Grype against it. SARIF is uploaded as a distinct category per arch (`grype-container-${postfix}-amd64`, `…-arm64`) so Code Scanning shows each side-by-side. CVE coverage is ~99% the same across arches for OS-package vulns; this flag exists for compliance/audit posture, not coverage.
- `build_args` (newline-separated `KEY=VALUE`) — appended to `APP_VERSION=` and `GIT_SHA=`, passed straight into the build. The lever for base-image chaining (see below).

Default behaviour is unchanged for single-platform consumers. Per-arch scanning is hardcoded to `linux/amd64` + `linux/arm64` for now; other platforms in `platforms` are pushed but not separately scanned.

`build-and-scan-docker.yml` (PR e2e flow) gets the same `build_args`, `additional_tags`, `use_gitversion_tags` inputs but stays single-arch — artifact-transferring a manifest list isn't worth the complexity for a runner-arch-only e2e gate.

### Tag composition: gitversion + additional_tags

Both `docker-container.yml` and `build-and-scan-docker.yml` accept:

- `additional_tags` (semicolon-separated tag-only strings, e.g. `bookworm;bookworm-slim`) — each becomes `${registry}/${repo}/${postfix}:${tag}` in the final tag list.
- `use_gitversion_tags` (default `true`) — when `false`, only `additional_tags` are pushed and gitversion's tag computation is skipped (gitversion still runs to populate the `version` and `is_alpha` outputs). Use this for matrix builds where gitversion's `latest` would collide between matrix legs sharing one image name (e.g. `sdr-base-wsh` × `bookworm`/`bullseye`/`buster`).

The composed `container_image_tags` workflow output reflects the final list, so downstream jobs (e.g. `image-push.yml`) see exactly what was pushed.

### Base-image chaining via build_args + image_digest

The `image_digest` workflow output is a digest-pinned reference to what was just pushed. Derived images that `FROM` a base image take the base-image ref as a `build_args` input and resolve it from the upstream job's output:

```yaml
sdr-base-runtime:
  uses: hwinther/reusable-workflows/.github/workflows/docker-container.yml@v2
  with:
    container_image_name_postfix: sdr/sdr-base-wsh
    build_context: compose/templates/sdr-base/bookworm/base-image
    dockerfile:    compose/templates/sdr-base/bookworm/base-image/Dockerfile
    platforms: "linux/amd64,linux/arm64"
    additional_tags: bookworm
    use_gitversion_tags: false

adsbexchange:
  needs: sdr-base-runtime
  uses: hwinther/reusable-workflows/.github/workflows/docker-container.yml@v2
  with:
    container_image_name_postfix: sdr/adsbexchange-wsh
    build_context: compose/templates/adsb/adsbexchange
    dockerfile:    compose/templates/adsb/adsbexchange/Dockerfile
    platforms: "linux/amd64,linux/arm64"
    build_args: |
      SDR_BASE_RUNTIME=ghcr.io/${{ github.repository }}/sdr/sdr-base-wsh@${{ needs.sdr-base-runtime.outputs.image_digest }}
```

The derived Dockerfile uses `ARG SDR_BASE_RUNTIME` and `FROM $SDR_BASE_RUNTIME AS runtime`, so the derived image is pinned to the byte the base was at the moment it was built — pushing a new base does not silently change what derived images point at, and a derived rebuild repins to whatever the latest base build produces.
