#!/usr/bin/env bash
set -euo pipefail

latest_stable_tag=$(
  gh api --paginate --slurp "repos/${GITHUB_REPOSITORY}/releases?per_page=100" |
    jq -er '
      [.[][] | select(.draft == false and .prerelease == false and .published_at != null)]
      | max_by([.published_at, .id])
      | .tag_name // ""
    '
)

if [[ -z "${latest_stable_tag}" ]]; then
  echo "No stable release has been published yet."
  exit 0
fi

stable_ref="refs/tags/${latest_stable_tag}"
git check-ref-format "${stable_ref}"
git fetch --no-tags origin "${stable_ref}"
stable_commit=$(git rev-parse --verify 'FETCH_HEAD^{commit}')

if ! git merge-base --is-ancestor "${stable_commit}" HEAD; then
  echo "Release commit is missing ${latest_stable_tag}, the latest published stable tag." >&2
  echo "Merge that tag into the target release branch through a PR and verify the new candidate." >&2
  exit 1
fi

echo "Release commit includes the latest published stable tag, ${latest_stable_tag}."
