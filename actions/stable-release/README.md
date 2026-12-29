# Stable release action

Every neuralmimicry repository publishes two kinds of GitHub Release:

- **Development builds.** These are prereleases (or one rolling release) that
  CI publishes from every green build of `main`, so the newest code is always
  downloadable.
- **Stable releases.** These are semver tags (`vX.Y.Z`) marked **Latest**,
  cut on a schedule from a build that has proved itself. This action makes
  them.

## `release`

1. Lists the commits on the release branch that are newer than the newest
   stable release. Version-bump commits (`chore: bump version ...`) are
   skipped.
2. Keeps a commit only if every `--required-check` pattern matches a check
   run that succeeded, and no other check failed. Checks that match a
   `--tolerated-check` pattern are the exception, and are named in the
   notes. Cancelled runs (superseded by a newer push) do not block.
3. Prefers a **soaked** build: one whose CI build prerelease has notes that
   match `--soak-marker`, for example a line `keep: pinned` or
   `soaked: production` added by the deploy tooling. Otherwise it takes the
   newest eligible commit that has been on the branch for at least
   `--min-age-hours` (48 by default).
4. Tags it:
   - `--tag-scheme next-patch`: the version in `--version-file` if it has no
     tag yet, otherwise the next patch after the newest stable tag.
   - `--tag-scheme bump-tag`: for repositories whose CI commits a version
     bump with its own `vX.Y.Z` tag after each build. The action uses the
     bump tag sitting directly on the chosen commit, and only when that bump
     changes nothing but `--bump-files`.
5. Writes notes:
   - highlights, either `--highlights-file` or an automatic summary;
   - provenance: the commit, the checks that passed, soak, and SHA-256 of
     each asset;
   - every merged pull request, grouped by area (the `area:` prefix of
     its title) or by kind (fix, docs, CI and so on);
   - a link to the full changelog.

   Internal host names and IP addresses are redacted.
6. If a CI prerelease matching `--asset-release-pattern` targets the chosen
   commit, its assets are copied byte for byte (checked against GitHub's
   SHA-256 digests), plus a `SHA256SUMS.txt`. Stable binaries are therefore
   the files CI tested; nothing is rebuilt.
7. Creates the release as a draft, uploads the assets, then publishes it
   and marks it Latest. If any step fails, the draft is deleted.

When nothing new qualifies, the action writes the reasons to the job
summary and exits successfully.

## `prune`

This deletes old development prereleases whose tag matches `--pattern`. It
always keeps:

- the newest `--keep` of them (20 by default);
- any that is younger than `--min-age-days` (30 by default);
- any whose notes contain a line `keep: pinned`;
- any that a stable release names as its source;
- `latest` and `latest-main`.

Git tags are never deleted, so every build stays traceable to its commit.

## Use

```yaml
on:
  schedule:
    - cron: "17 6 * * 1"   # weekly, Monday 06:17 UTC
  workflow_dispatch:
    inputs:
      dry_run: { type: boolean, default: false }
      sha: { default: "" }
      highlights: { default: "" }
jobs:
  stable-release:
    runs-on: [self-hosted, Linux, X64]
    permissions:
      contents: write
    steps:
      - uses: neuralmimicry/.github/actions/stable-release@main
        with:
          token: ${{ github.token }}
          dry-run: ${{ inputs.dry_run || false }}
          sha: ${{ inputs.sha }}
          highlights: ${{ inputs.highlights }}
          args: |
            --name=Example
            --required-check=^Test$
            --version-file=pyproject.toml
```

A tag created with `github.token` does not start other workflows, so a
stable release never triggers a second build. Run the script locally with
`--dry-run` to preview a release:
`GH_TOKEN=... python3 stable_release.py release --repo owner/name --name X --dry-run`.
