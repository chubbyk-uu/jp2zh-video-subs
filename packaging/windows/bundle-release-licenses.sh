#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
    echo "Usage: $0 PACKAGE_ROOT [PROXY_URL]" >&2
    exit 2
fi

package_root="$(realpath "$1")"
proxy_url="${2:-}"
licenses="$package_root/licenses"
qt_licenses="$licenses/qt-pyside"
model_licenses="$licenses/models"
opencc_licenses="$licenses/opencc"

case "$licenses/" in
    "$package_root/"*) ;;
    *)
        echo "Refusing to write outside package root: $licenses" >&2
        exit 3
        ;;
esac

proxy_args=()
if [[ -n "$proxy_url" ]]; then
    proxy_args=(--proxy "$proxy_url")
fi
mkdir -p "$qt_licenses" "$model_licenses" "$opencc_licenses"

download() {
    local url="$1"
    local output="$2"
    curl --fail --location --retry 3 \
        "${proxy_args[@]}" \
        --output "$output.part" \
        "$url"
    mv "$output.part" "$output"
}

download https://www.gnu.org/licenses/lgpl-3.0.txt "$qt_licenses/LGPL-3.0.txt"
download https://www.gnu.org/licenses/gpl-3.0.txt "$qt_licenses/GPL-3.0.txt"
download https://doc.qt.io/qtforpython-6/licenses.html "$qt_licenses/Qt-for-Python-third-party-licenses.html"
download https://www.qt.io/development/open-source-lgpl-obligations "$qt_licenses/Qt-LGPL-obligations.html"

download https://raw.githubusercontent.com/BYVoid/OpenCC/ver.1.4.1/LICENSE "$opencc_licenses/LICENSE"
download https://raw.githubusercontent.com/BYVoid/OpenCC/ver.1.4.1/AUTHORS "$opencc_licenses/AUTHORS"

download https://opensource.org/license/mit "$model_licenses/MIT.html"
download https://www.apache.org/licenses/LICENSE-2.0.txt "$model_licenses/Apache-2.0.txt"
download https://creativecommons.org/licenses/by-nc-sa/4.0/legalcode.txt \
    "$model_licenses/CC-BY-NC-SA-4.0.txt"
source_root="$(realpath "$(dirname "$0")/../..")"
model_cards="$(python3 - "$source_root/scripts" <<'PYTHON'
import sys
sys.path.insert(0, sys.argv[1])
from model_catalog import MODEL_DOWNLOAD_SPECS

names = {
    "galtransl-7b": "sakura-galtransl",
    "qwen-asr-1.7b": "qwen-asr",
    "sugoi-14b": "sugoi-14b-ultra",
    "speaker-gender": "voice-gender-classifier",
}
for spec in MODEL_DOWNLOAD_SPECS:
    if not spec.revision:
        raise SystemExit(f"Model {spec.key} has no pinned revision")
    name = names.get(spec.key, spec.key)
    print(f"https://huggingface.co/{spec.repo_id}/raw/{spec.revision}/README.md {name}-README.md")
PYTHON
)"
while read -r url filename; do
    download "$url" "$model_licenses/$filename"
done <<< "$model_cards"
install -m 0644 \
    "$(dirname "$0")/MODEL_LICENSE_STATUS.txt" \
    "$model_licenses/MODEL_LICENSE_STATUS.txt"

printf 'Release license material written to %s\n' "$licenses"
