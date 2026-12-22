#!/bin/zsh -f
# Set up a private local runtime. No credentials are handled by this launcher.
set -eu
umask 077
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd -P -- "${0:A:h}"

stop() {
    print -u2 -r -- "$1"
    exit 1
}

[[ -t 0 && -t 1 ]] || stop "Open Start.command from Finder or macOS Terminal."
[[ -f ./daemon.py && -f ./trade.py && -f ./dashboard.py && -f ./kalshi_api.py ]] || stop "Extract the entire Kalshi-Trader folder first."

# Use a native CPython where possible, including python.org universal builds.
base=""
for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /opt/homebrew/opt/python@3.14/bin/python3.14 /usr/local/opt/python@3.14/bin/python3.14 /opt/homebrew/opt/python@3.13/bin/python3.13 /usr/local/opt/python@3.13/bin/python3.13 /usr/bin/python3; do
    [[ -x "$candidate" ]] || continue
    if tag=$("$candidate" -I -B -c '
import platform, sys, sysconfig, venv
arch = platform.machine()
if (sys.platform != "darwin" or sys.implementation.name != "cpython"
        or arch not in ("arm64", "x86_64") or sys.version_info < (3, 9, 2)
        or (sys.version_info[:2] == (3, 13) and sysconfig.get_config_var("Py_GIL_DISABLED"))
        or sys.version_info >= (3, 16) or (arch == "x86_64" and sys.version_info >= (3, 15))):
    sys.exit(1)
print(arch + "-" + sysconfig.get_config_var("SOABI"))
' 2>/dev/null); then
        base="$candidate"
        break
    fi
done
[[ -n "$base" ]] || stop "Install Python 3.13 or 3.14 for macOS from https://www.python.org/downloads/macos/ and reopen Start.command."

private_dir="$HOME/Library/Application Support/Kalshi-Trader"
runtime="$private_dir/env-v1-$tag"
python="$runtime/bin/python3"
for item in "$private_dir" "$runtime"; do
    [[ ! -L "$item" && ( ! -e "$item" || ( -d "$item" && -O "$item" ) ) ]] || stop "The private runtime location is unsafe."
done

runtime_ready() {
    [[ -x "$python" && -f "$runtime/pyvenv.cfg" ]] || return 1
    "$python" -I -B -c '
import certifi, platform, sys
from importlib.metadata import version
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
pins = {
    "cryptography": "51.0.1" if platform.machine() == "arm64" else "48.0.1",
    "certifi": "2026.11.20",
    "cffi": "2.1.1" if sys.version_info >= (3, 10) else "2.0.0",
    "pycparser": "3.12" if sys.version_info >= (3, 11) else "2.23",
}
if sys.version_info < (3, 11):
    pins["typing-extensions"] = "4.16.0"
sys.exit(sys.prefix == sys.base_prefix or any(version(k) != v for k, v in pins.items()))
' 2>/dev/null
}

# Reopening an installed dashboard cannot opt in to trading or create a second worker.
if "$base" -I -B ./daemon.py open; then
    exit 0
else
    result=$?
    [[ "$result" == 3 ]] || exit "$result"
fi
print -r -- "Set up the private dashboard in this Mac account. It will open in your browser."
print -r -- "A background login service keeps it available after you close Terminal."
print -r -- "No orders until you start trading on the dashboard. Stop.command requests a stop."
print -r -- "This installs the app and any missing pinned Python libraries from PyPI."
read -r "answer?Type INSTALL to set up the dashboard or press Return to exit. "
[[ "$answer" == INSTALL ]] || exit 0
if ! runtime_ready; then
    print -r -- "First-time setup installs pinned Python libraries from PyPI in this private folder"
    print -r -- "$runtime"
    print -r -- "The installer checks package hashes. Setup never uses a Kalshi key."
    /bin/mkdir -p "$private_dir" "$runtime"
    /bin/chmod 700 "$private_dir" "$runtime"
    "$base" -I -B -m venv "$runtime" || stop "Could not create the private Python environment."
    # Intel uses the last universal2 build. Only Ed25519 and PEM loading use
    # cryptography. Certificate checks use Python ssl with certifi.
    PIP_CONFIG_FILE=/dev/null "$python" -I -B -m pip --isolated --disable-pip-version-check \
        install --no-input --no-cache-dir --only-binary=:all: --require-hashes \
        --index-url https://pypi.org/simple --requirement /dev/stdin <<'PYPI_PINS'
cryptography==51.0.1 ; platform_machine == "arm64" \
    --hash=sha256:bd30acaa76c9f3a0037cb2a9250558bf207b98b9fc97dc1322654986f8a789c2 \
    --hash=sha256:890b7fa3558f189b2e23386f4465f43ba1271b94e15b5740b742b29317d4643b \
    --hash=sha256:6751dd8c1aedc60b4fe0bb2cac64cd09aace74025b0d3214c6a958e7ecf724d2 \
    --hash=sha256:2dee44de9454b6530a36f2eb8cc4945c4240b9c5684f6196b19500c5ab647fff
cryptography==48.0.1 ; platform_machine == "x86_64" \
    --hash=sha256:3e4a1a3232eef2e6c732827d5722db29a0cc8b27af2a4d865b094cf954be9ca1 \
    --hash=sha256:f817adc181390bd54f2f700107a7419040fb7c1bdf2fc26f36551a06a68c3345 \
    --hash=sha256:4fdc69f8e4316bcf0c8c8ec1f26f285d12e8142d88d96c876a59a03be3f6ae67
certifi==2026.11.20 \
    --hash=sha256:7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f
cffi==2.1.1 ; python_version >= "3.10" \
    --hash=sha256:baed1e86cc735622097354b9d1281406caf42ff42a886d29faa8e8d1630333be \
    --hash=sha256:ca82be1a1d406ecfe1d25dc16cb33488e5a16bf4438c9fb590484ea29d92478b \
    --hash=sha256:c8d2c9fd1f2d16f780d15127abb050d13d1a76c03a4bd87d7e4980e45e511e12 \
    --hash=sha256:398aff33cee2767e3e781d2554c54bd0dff386bb437581e0d8011fde1a942ec1 \
    --hash=sha256:c8c69575568085ba0b1b10c0249d779a214aea6f6522e949a0fc9fb0fcb449d0 \
    --hash=sha256:f81b3b8f3d4e343550fa4baa0e479bba9f2d29ce9c2e9b51d1ce1718d7442fcf \
    --hash=sha256:9d2055050ea716bd38b7f7f1579c275386646b4894c155a3e2f3cd62ed41b7c6 \
    --hash=sha256:19ee6127ee34de7d83ce3d371ebc5ed91addbdcc39f9ab15ce4eb35a4e534971 \
    --hash=sha256:d28630f5854ab07ab1fd4aba756de52326c82e6be15d414b12793f1975048b54 \
    --hash=sha256:661c298b4821edebead0c91edd2b00374d67ad7c5a1f7a91d4442633b79d6a72 \
    --hash=sha256:7750c6449dff7864bb9bb27ddfb0267756189201a3afc911d82b3caacd70dfc3 \
    --hash=sha256:0beceaabe56af686895136a2de78db54ecd8e4046b236b8fd6d6cb61389e9bf2 \
    --hash=sha256:fb92203a88b3d3053034db775110081c49d28be6551923805e039924093761e4 \
    --hash=sha256:2ae64be792b8966f2c69538199728b290e34726562896df1e5dc8ffd8d8188e8 \
    --hash=sha256:c26608d2222fb1e94487e4a387d85f13eb55d5ed725cb25a0c589ac4ee60e7bc \
    --hash=sha256:4be96343e422f2dfcd12ab5c9f5aebe03f82f737c6bffeca6830b3875cb44aab
cffi==2.0.0 ; python_version < "3.10" \
    --hash=sha256:fe562eb1a64e67dd297ccc4f5addea2501664954f2692b69a76449ec7913ecbf \
    --hash=sha256:de8dad4425a6ca6e4e5e297b27b5c824ecc7581910bf9aee86cb6835e6812aa7
pycparser==3.12 ; python_version >= "3.11" \
    --hash=sha256:a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e
pycparser==2.23 ; python_version < "3.11" \
    --hash=sha256:e5c6e8d3fbad53479cab09ac03729e0a9faf2bee3db8208a550daf5af81a5934
typing-extensions==4.16.0 ; python_version < "3.11" \
    --hash=sha256:481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8
PYPI_PINS
    runtime_ready || stop "The local dependency checks failed."
fi
exec "$python" -I -B ./daemon.py start
