#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 ]]; then
    echo "Usage: $0 SOURCE_ROOT LAB_ROOT" >&2
    exit 2
fi

source_root="$(realpath "$1")"
lab_root="$(realpath "$2")"
package_root="$lab_root/package/jp2zh-video-subs"

case "$package_root/" in
    "$lab_root/"*) ;;
    *)
        echo "Refusing to write outside lab root: $package_root" >&2
        exit 3
        ;;
esac

mkdir -p \
    "$lab_root/build" \
    "$lab_root/cache/downloads" \
    "$lab_root/cache/pip" \
    "$lab_root/cache/temp" \
    "$lab_root/logs" \
    "$lab_root/test-data" \
    "$package_root/app" \
    "$package_root/bin" \
    "$package_root/cache/huggingface" \
    "$package_root/cache/numba" \
    "$package_root/cache/temp" \
    "$package_root/cache/torch" \
    "$package_root/config" \
    "$package_root/licenses" \
    "$package_root/models" \
    "$package_root/outputs" \
    "$package_root/runtime" \
    "$package_root/work"

rsync -a --delete --delete-excluded \
    --exclude '__pycache__/' \
    --exclude '*.pyc' \
    --exclude '/ab_blind_test*' --include '/evaluation_core.py' --exclude '/*evaluation*.py' \
    --exclude '/evaluate_subtitles.py' --exclude '/build_translation_review.py' \
    --exclude '/probe_qwen_stage6.py' --exclude '/run_qwen_stage6_benchmark.py' \
    --exclude '/subtitle_benchmark.py' --exclude '/update-gui-translations.sh' --exclude '*.ts' \
    "$source_root/scripts/" "$package_root/app/scripts/"

for catalog in languages.json jp2zh_zh_CN.qm jp2zh_zh_TW.qm; do
    if [[ ! -f "$package_root/app/scripts/jp2zh_gui/translations/$catalog" ]]; then
        echo "Missing GUI language catalog: $catalog" >&2
        exit 5
    fi
done

# Keep screenshots offline. Link source-only guides to the repository so the
# portable README has no dangling paths into an absent checkout.
install -d "$package_root/app/docs/images"
for image in gui-zh-cn.png gui-en.png; do
    install -m 0644 "$source_root/docs/images/$image" "$package_root/app/docs/images/$image"
done
for readme in README.md README-EN.md; do
    sed -E 's@\]\(docs/([[:alnum:]_-]+\.md)\)@](https://github.com/chubbyk-uu/jp2zh-video-subs/blob/main/docs/\1)@g' \
        "$source_root/$readme" > "$package_root/app/$readme"
done
install -m 0644 "$source_root/LICENSE" "$package_root/app/LICENSE"
install -m 0644 "$source_root/LICENSE" "$package_root/LICENSE"
install -m 0644 "$source_root/packaging/windows/INSTALL-CN.txt" "$package_root/INSTALL-CN.txt"
install -m 0644 "$source_root/packaging/windows/INSTALL-EN.txt" "$package_root/INSTALL-EN.txt"
install -m 0644 "$source_root/THIRD_PARTY_NOTICES.md" "$package_root/app/THIRD_PARTY_NOTICES.md"
install -m 0644 "$source_root/THIRD_PARTY_NOTICES.md" "$package_root/THIRD_PARTY_NOTICES.md"
install -m 0644 "$source_root/requirements.txt" "$package_root/app/requirements.txt"
install -m 0644 "$source_root/requirements-gui.txt" "$package_root/app/requirements-gui.txt"
install -m 0644 "$source_root/packaging/windows/runtime-versions.txt" "$package_root/config/runtime-versions.txt"
install -m 0644 "$source_root/packaging/windows/runtime-lock.txt" "$package_root/config/runtime-lock.txt"
install -m 0644 "$source_root/packaging/windows/launch.cmd" "$package_root/launch.cmd"
install -m 0644 "$source_root/packaging/windows/launch-debug.cmd" "$package_root/launch-debug.cmd"
install -m 0644 "$source_root/packaging/windows/launch-env.cmd" "$package_root/launch-env.cmd"
install -m 0644 "$source_root/packaging/windows/hf.cmd" "$package_root/hf.cmd"
"$source_root/packaging/windows/build-launcher.sh" "$source_root" "$package_root"
for legacy_entry in \
    "$package_root/启动字幕工具.cmd" \
    "$package_root/启动字幕工具-调试.cmd" \
    "$package_root/app/README-CN.md"; do
    if [[ -e "$legacy_entry" ]]; then
        unlink "$legacy_entry"
    fi
done

printf 'Portable layout staged at %s\n' "$package_root"
