#!/usr/bin/env bash
# Run the base revision's policy against PR history; never execute the PR's code.
set -euo pipefail

cd -- "$PR_DIR"
HEAD_SHA=$(git rev-parse --verify HEAD)
for sha in "$BASE" "$HEAD_SHA"; do
  [[ $sha =~ ^[0-9a-f]{40}$ ]] || { echo '::error::invalid base or head commit'; exit 1; }
done
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
curl -sSfL -o "$tmp/gl.tgz" https://github.com/gitleaks/gitleaks/releases/download/v8.21.2/gitleaks_8.21.2_linux_x64.tar.gz
echo "5bc41815076e6ed6ef8fbecc9d9b75bcae31f39029ceb55da08086315316e3ba  $tmp/gl.tgz" | sha256sum -c -
tar -xzf "$tmp/gl.tgz" -C "$tmp" gitleaks
# The PR must not configure its own scanner: drop its gitleaks files from this scan-only
# checkout, use the built-in rules, an ignore file outside the checkout, and ignore gitleaks:allow.
# --text beats a .gitattributes binary mark; first-parent diffs show secrets added in merge commits.
rm -rf -- .gitleaks.toml .gitleaksignore
printf '[extend]\nuseDefault = true\n' > "$tmp/gitleaks.toml"
"$tmp/gitleaks" git --no-banner --redact --config "$tmp/gitleaks.toml" \
  --gitleaks-ignore-path "$tmp/no-ignore-file" --ignore-gitleaks-allow \
  --log-opts="--text --no-textconv --no-ext-diff --diff-merges=first-parent $BASE..$HEAD_SHA" .

base=$(git merge-base "$BASE" "$HEAD_SHA")
# $2 at commit $1, without the commits and versions of its pinned actions.
unpinned() { git show "$1:$2" | sed -E 's/^( *(- )?uses: [^ @]+)@[0-9a-f]{40} +# v[0-9.]+$/\1/'; }
# Its pinned actions: repository, commit, version.
pins() { git show "$1:$2" | sed -nE 's~^ *(- )?uses: ([^/ ]+/[^/@ ]+)(/[^@ ]*)?@([0-9a-f]{40}) +# (v[0-9.]+)$~\2 \4 \5~p'; }

# A Dependabot pull request needs no owner when it only moves pinned actions, in place, each to the commit of the same
# or a later version tag in the action's own repository. It does not merge by itself: another reviewer reads it first.
official_pins() {
  local file old new name was from sha to refs
  [ "$author" = 'dependabot[bot]' ] || return 1
  while IFS= read -r file; do
    [[ $file =~ ^\.github/workflows/[A-Za-z0-9_-]+\.yml$ ]] || return 1
    old=$(unpinned "$base" "$file") && new=$(unpinned "$HEAD_SHA" "$file") && [ "$old" = "$new" ] || return 1
    while read -r name was from _ sha to; do
      [ "$was $from" != "$sha $to" ] || continue
      [ "$(printf '%s\n' "$from" "$to" | sort -V | tail -n1)" = "$to" ] || return 1
      # An annotated tag lists its commit last, as "^{}".
      refs=$(git ls-remote "https://github.com/$name" "refs/tags/$to" "refs/tags/$to^{}") ||
        { echo "::error::could not read the tags of $name"; exit 1; }
      [ "$(tail -n1 <<< "$refs" | cut -f1)" = "$sha" ] || return 1
    done < <(paste -d' ' <(pins "$base" "$file") <(pins "$HEAD_SHA" "$file"))
  done <<< "$files"
}

# The jobs of ci.yml that make the approval happen, without comments and action versions. Other jobs may be added, renamed
# or removed, so of a `needs` list only these two names count.
approval() {
  unpinned "$1" .github/workflows/ci.yml | awk '
    /^ *(#|$)/ { next }
    /^ ? ?[^ ]/ { keep = /^  (safety|owner-approval|ci-passed):/ }
    keep && /^    needs: \[[^]#]*\]$/ { print "needs", /[[ ,]safety[],]/, /[[ ,]owner-approval[],]/; next }
    keep'
}

author=$(gh api "repos/$REPO/pulls/$PR" --jq .user.login)
files=$(gh api --paginate "repos/$REPO/pulls/$PR/files?per_page=100" --jq '.[] | .filename, (.previous_filename // empty)')
# An absent optional list is allowed; API failures must still fail the check.
entries=$(gh api "repos/$REPO/contents/.github?ref=$BASE" --jq '.[].name')
listed=''
if grep -Fxq 'safety-critical.txt' <<< "$entries"; then
  listed=$(gh api -H 'Accept: application/vnd.github.raw' "repos/$REPO/contents/.github/safety-critical.txt?ref=$BASE")
fi
# Changes to the CI workflow require owner review.
rules=$(printf '%s\n%s\n%s\n' '^\.github/(scripts/safety\.sh|safety-critical\.txt|workflows/ci\.yml)$ :: changes the merge safety check itself' \
  '(^|/)(\.gitleaks|\.gitattributes$) :: changes what the secret scan sees' "$listed")
owner=0
while IFS= read -r line; do
  case "$line" in ''|'#'*) continue ;; esac
  re=${line%% :: *}; why=${line#* :: }
  if hit=$(grep -E -m1 -- "$re" <<< "$files"); then
    echo "::notice::needs owner: $hit ($why)"
    owner=1
  elif [ "$?" -ne 1 ]; then
    echo '::error::invalid critical-path rule on the base revision'
    exit 1
  fi
done <<< "$rules"
if [ "$owner" -eq 0 ]; then
  echo 'no critical effect listed for the changed files'
elif official_pins; then
  echo '::notice::official action releases only: no owner approval, another reviewer reads it before the merge'
  owner=0
else
  # The "Owner approval" job waits in the owner-approval environment. Fail here if that wait would not happen.
  guards=$(gh api "repos/$REPO/environments/owner-approval" --jq '.protection_rules[].type') ||
    { echo '::error::needs owner: the owner-approval environment could not be read'; exit 1; }
  if ! grep -Fxq required_reviewers <<< "$guards"; then
    echo '::error::needs owner: the owner-approval environment has no required reviewer'
    exit 1
  fi
  if [ "$(approval "$base")" != "$(approval "$HEAD_SHA")" ]; then
    echo '::error::needs owner: ci.yml changes how the approval works (safety, owner-approval or ci-passed, beyond the names in needs)'
    exit 1
  fi
fi
echo "needs_owner=$([ "$owner" -eq 1 ] && echo true || echo false)" >> "$GITHUB_OUTPUT"
