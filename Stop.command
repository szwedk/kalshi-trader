#!/bin/zsh -f
set -eu
umask 077
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd -P -- "${0:A:h}"
action=stop
if (( $# > 0 )); then
    [[ $# == 1 && "$1" == --unload ]] || { print -u2 'Use Stop.command or Stop.command --unload'; exit 1; }
    action=unload
fi
root="$HOME/Library/Application Support/Kalshi-Trader"
[[ -d "$root" && ! -L "$root" && -O "$root" ]] || { print -u2 "Cannot locate the local dashboard. Check orders directly on Kalshi."; exit 1; }
# Remains effective if the browser, runtime or server is unavailable.
if [[ ! -e "$root/STOP" && ! -L "$root/STOP" ]]; then
    ( setopt NO_CLOBBER; print -r -- STOP > "$root/STOP" ) || print -u2 "Verify stop status in Kalshi."
fi
for py in "$root"/env-v1-*/bin/python3(N) /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /usr/bin/python3; do
    if [[ -x "$py" && -f ./daemon.py ]] && "$py" -I -B -c 'import sys; sys.exit(sys.version_info < (3,9))' >/dev/null 2>&1; then
        exec "$py" -I -B ./daemon.py "$action"
    fi
done
print -u2 "Stop marker requested. Controller unreachable. Check your Kalshi orders and positions immediately."
exit 1
