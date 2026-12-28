# Release process

[English](RELEASING.md) · [Русский](RELEASING_RU.md)

CleanArr release notes are always written in Russian and English. A release tag publishes the multi-architecture container image and native DEB/RPM packages from the same commit.

## Branches

- `main` holds the source of the latest published stable release. Create
  `release/vX.Y.Z` from `origin/main` when development for that version begins.
- For each feature, fix, maintenance task, or release preparation change,
  branch from the target `release/vX.Y.Z` and open the PR against it.
- For a hotfix, start a new `release/vX.Y.Z` for the next patch version from
  the latest published stable tag. Develop or backport the fixes in that
  branch through PRs. If the base tag predates this process, bring over the
  release workflow changes as well.
- After successful publication, merge the tagged release branch into `main`
  via PR and verify that the source trees of `origin/main` and the tag match.
  Keep the release branch at the tagged commit. Forward-port hotfixes still
  needed in any open development release through PRs to those branches.

For the transition, start the first regular release branch from the current
`origin/main` to include fixes already merged there. Synchronize `main` with
the stable tag once that release is published.

## Forward-port a hotfix

After publishing a hotfix, open a synchronization PR into each active
release branch that still lacks the stable tag. For example, to bring
`v2.1.1` into `release/v2.2.0`:

```bash
git fetch origin tag v2.1.1
git fetch origin release/v2.2.0
git switch -c codex/sync-v2.1.1-into-v2.2.0 FETCH_HEAD
git merge --no-ff --no-commit v2.1.1
```

If Git reports conflicts, resolve them on the working branch. Use the target
version of the code and adapt the behavior fixed by the hotfix to it. Keep
the target release's package and API version, and keep the hotfix release
notes alongside the target release notes. Explain any adapted fix in the PR
and run its regression tests on the result. For deletion changes, verify both
the corrected behavior and the existing fail-closed cases.

Commit the merge and open the PR against `release/v2.2.0`. Use **Create a
merge commit** so the release branch retains the published tag in its
ancestry. This applies even if the fix is already present in another form.
After merging the PR, verify the remote branch:

```bash
git fetch origin release/v2.2.0
git merge-base --is-ancestor v2.1.1 FETCH_HEAD
```

## Prepare

1. On `release/vX.Y.Z`, update the version in `backend/pyproject.toml` and `backend/src/cleanarr/api/app.py`.
2. Add `docs/releases/vX.Y.Z.md` using this exact structure:

```markdown
## Русский

### Изменения

- ...

## English

### Changes

- ...
```

3. Push the release branch and check the Quality gates run for its final
   commit. Run Real-service compatibility against the same branch and verify
   its run SHA matches. It includes the digest-pinned compatibility stack
   and the upgrade/rollback rehearsal from the [compatibility matrix](COMPATIBILITY.md).
4. Keep the final commit fixed after the required checks pass. Get explicit
   approval before publishing the tag.

For the v2.0 release candidate, run the compatibility profile that proves the
existing normalized reads and pause/resume contracts for all four adapters,
then rehearse the latest stable v1.1.0 state into database schema 6 and runtime
configuration schema 4 and back through the automatically created verified
schema-v3 sidecar. Keep the direct populated v5-to-v6 and config-v3-to-v4
migration tests as separate evidence. Do not describe the candidate as ready
until all evidence passes from the release commit.

## Publish

```bash
git fetch origin release/vX.Y.Z
# Confirm FETCH_HEAD matches the reviewed commit and both successful workflow runs.
git tag -a vX.Y.Z -m "CleanArr X.Y.Z" FETCH_HEAD
git push origin refs/tags/vX.Y.Z
```

`.github/workflows/docker-release.yml` then:

- queues release runs in one repository-wide concurrency group;
- verifies that the tag points to the current tip of `release/vX.Y.Z`;
- checks that the most recently published stable GitHub Release tag is an
  ancestor of the release commit, and repeats the check before publishing the
  container and GitHub Release assets so a partial rerun uses current data;
- blocks publication until the ordinary quality suite and real-service
  compatibility/upgrade gate both pass from a clean checkout;
- builds and publishes GHCR images for `linux/amd64` and `linux/arm64`;
- builds DEB and RPM packages for `amd64` and `arm64` on native runners;
- creates or updates the GitHub Release with `docs/releases/vX.Y.Z.md`;
- uploads packages, SPDX JSON SBOMs, and `SHA256SUMS`;
- creates signed GitHub artifact attestations for release files and build/SBOM
  attestations for the GHCR image digest.

The required quality workflow fails on fixable high/critical dependency or
container vulnerabilities, committed secrets, and high/critical deployment
misconfiguration findings reported by Trivy. A release must not bypass a red
scan. The compatibility workflow must also prove the published dependency
matrix and backup-based rollback. A release must not bypass either red gate.

## Verify downloaded artifacts

```bash
sha256sum --check SHA256SUMS
gh attestation verify cleanarr_X.Y.Z_amd64.deb -R mambastick/Cleanarr
gh attestation verify oci://ghcr.io/mambastick/cleanarr:X.Y.Z -R mambastick/Cleanarr
```

The checksum proves that a download matches the release manifest. The
attestation additionally binds the artifact or image digest to this repository,
commit, and GitHub Actions build identity. SPDX JSON files in the release assets
describe the container and native-package dependency sets.

Do not move or recreate a published tag. If artifact publication must be recovered, use the manual workflow with the existing tag and confirm that the source version matches it.

## Manual artifact recovery

```bash
gh workflow run docker-release.yml \
  --ref vX.Y.Z \
  -f release_tag=vX.Y.Z \
  -f publish=true
```

This rebuilds native packages from the tag of an already published GitHub Release. Manual recovery
only republishes native packages and their release metadata. Preserve and verify
the original container digest and attestations.
