#!/bin/zsh -f
set -eu
cd -P -- "${0:A:h}"
if [[ ! -f "$PWD/dashboard.py" ]]; then
    print -u2 "Extract the complete Kalshi-Trader folder first."
    exit 1
fi
if ! /usr/bin/open -a "Visual Studio Code" "$PWD" "$PWD/dashboard.py"; then
    print -u2 "Install Visual Studio Code from https://code.visualstudio.com/ and try again."
    exit 1
fi
