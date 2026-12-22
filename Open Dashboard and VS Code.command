#!/bin/zsh -f
# Use the Python standard library for all checks before Start.command installs dependencies.
set -eu
umask 077
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd -P -- "${0:A:h}"

[[ "$OSTYPE" == darwin* && -t 0 && -t 1 ]] || {
    print -u2 "Open this file on your Mac from Finder or Terminal."
    exit 1
}
for file in mac_setup.py daemon.py local_http.py 'Open in VS Code.command' Start.command Stop.command; do
    [[ -f "$file" && ! -L "$file" ]] || {
        print -u2 "Extract the complete Kalshi Trader folder before opening this file."
        exit 1
    }
done
for py in /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /opt/homebrew/opt/python@3.14/bin/python3.14 /usr/local/opt/python@3.14/bin/python3.14 /opt/homebrew/opt/python@3.13/bin/python3.13 /usr/local/opt/python@3.13/bin/python3.13 /usr/bin/python3; do
    if [[ -x "$py" ]] && "$py" -I -B -c 'import sys; sys.exit(sys.version_info < (3,9,2))' >/dev/null 2>&1; then
        exec "$py" -I -B ./mac_setup.py
    fi
done
print -u2 "Install Python 3.13 or 3.14 from https://www.python.org/downloads/macos/ and reopen this file."
exit 1
