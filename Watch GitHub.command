#!/bin/zsh -f
# Opt-in source updates. The trading service runs from its own installed directory.
set -eu
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export GIT_TERMINAL_PROMPT=0
cd -P -- "${0:A:h}"
[[ $# -eq 0 || ( $# -eq 1 && "$1" == "--once" ) ]] || exit 2
if [[ ! -d .git || -L .git || ! -f ./dashboard.py ]]; then
    print -u2 "Open a Git clone of https://github.com/szwedk/kalshi-trader in VS Code. ZIP folders cannot sync."
    exit 1
fi
sync_sources() {
    local remote branch edits before updated
    remote=$(git remote get-url origin) || return 1
    case ${remote%.git} in
        "https://github.com/szwedk/kalshi-trader"|"git@github.com:szwedk/kalshi-trader") ;;
        *) print -u2 "Unexpected origin. No update attempted."; return 1 ;;
    esac
    branch=$(git symbolic-ref --short -q HEAD) || branch=""
    edits=$(git status --porcelain --untracked-files=normal) || return 1
    if [[ "$branch" != main || -n "$edits" ]]; then
        print "Paused. Waiting for a clean main branch."
        return 0
    fi
    if ! git fetch --quiet --no-tags --no-recurse-submodules origin refs/heads/main:refs/remotes/origin/main; then
        print -u2 "Could not fetch main. Your working files were left alone."
        return 1
    fi
    before=$(git rev-parse HEAD) || return 1
    updated=$(git rev-parse --verify 'refs/remotes/origin/main^{commit}') || return 1
    [[ "$before" != "$updated" ]] || return 0
    if ! git merge-base --is-ancestor "$before" "$updated"; then
        print -u2 "Local history differs from GitHub. Review it in VS Code."
        return 1
    fi
    # Check again because a fetch may take time. Do not stash or discard edits.
    [[ "$(git symbolic-ref --short -q HEAD)" == main && "$(git rev-parse HEAD)" == "$before" ]] || return 1
    edits=$(git status --porcelain --untracked-files=normal) || return 1
    [[ -z "$edits" ]] || return 0
    git merge --ff-only --no-overwrite-ignore --no-edit "$updated" || return 1
    print "Source updated. The installed trading service is unchanged."
}
if [[ $# -eq 1 ]]; then
    sync_sources
    exit $?
fi
print "Watching GitHub once a minute. Press Control-C to stop. Only a clean main branch will update."
while true; do
    sync_sources || exit 1
    sleep 60
done
