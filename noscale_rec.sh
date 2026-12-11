if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    COLOR_RESET=$'\033[0m'
    COLOR_PROGRESS=$'\033[1;32m'
    COLOR_SKIP=$'\033[1;33m'
    COLOR_ERROR=$'\033[1;31m'
else
    COLOR_RESET=""
    COLOR_PROGRESS=""
    COLOR_SKIP=""
    COLOR_ERROR=""
fi

current_temp=""
cleanup_temp() {
    if [ -n "$current_temp" ] && [ -e "$current_temp" ]; then
        rm -f -- "$current_temp"
    fi
    current_temp=""
}

on_signal() {
    trap - INT TERM
    printf '\n%s已中断，退出脚本。%s\n' "$COLOR_ERROR" "$COLOR_RESET"
    cleanup_temp
    exit "$1"
}

trap 'on_signal 130' INT
trap 'on_signal 143' TERM

find_videos() {
    find . -type f ! -iname "half_*" \( -iname "*.mp4" -o -iname "*.mkv" -o -iname "*.avi" -o -iname "*.mov" -o -iname "*.flv" -o -iname "*.webm" \) -print0
}

total=$(( $(find_videos | tr -cd '\0' | wc -c) ))
index=0

# 使用进程替代让 while 在当前 shell 中运行，确保 Ctrl+C 能退出整个脚本。
while IFS= read -r -d '' f; do
    index=$((index + 1))
    dir=$(dirname "$f")
    filename=$(basename "$f")
    out="$dir/half_$filename"

    if [ -e "$out" ]; then
        printf '%s[%d/%d] 跳过（输出已存在）: %s%s\n' \
            "$COLOR_SKIP" "$index" "$total" "$f" "$COLOR_RESET"
        continue
    fi

    printf '%s[%d/%d] 压缩: %s%s\n' \
        "$COLOR_PROGRESS" "$index" "$total" "$f" "$COLOR_RESET"
    temp="${out%.*}.part.$$.${out##*.}"
    current_temp="$temp"

    ffmpeg -hide_banner \
        -nostdin -y \
        -threads 0 \
        -i "$f" \
        -c:v h264_nvenc \
        -pix_fmt yuv420p \
        -preset p7 \
        -cq 35 \
        -c:a copy "$temp"
    status=$?

    case "$status" in
        130|143) on_signal "$status" ;;
        0)
            if mv -f -- "$temp" "$out"; then
                current_temp=""
            else
                cleanup_temp
                printf '%s  ！无法保存输出文件: %s%s\n' \
                    "$COLOR_ERROR" "$out" "$COLOR_RESET"
            fi
            ;;
        *) printf '%s  ！ffmpeg 处理失败: %s%s\n' \
               "$COLOR_ERROR" "$f" "$COLOR_RESET"
           cleanup_temp
           ;;
    esac
done < <(find_videos)
