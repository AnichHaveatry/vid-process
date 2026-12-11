#!/usr/bin/env bash
#
# 递归重新编码视频，输出到同目录的 half_* 文件。
# 先写入临时文件，成功后再改名；中断或失败时删除临时文件。
#
set -u

OUTPUT_PREFIX="half_"

if [[ -t 1 && -z ${NO_COLOR:-} ]]; then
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

temp_path=""

cleanup_temp() {
    [[ -z $temp_path ]] && return
    rm -f -- "$temp_path"
    temp_path=""
}

on_signal() {
    trap - INT TERM
    printf '\n%s已中断，退出脚本。%s\n' "$COLOR_ERROR" "$COLOR_RESET"
    cleanup_temp
    exit "$1"
}

trap 'on_signal 130' INT
trap 'on_signal 143' TERM

print_status() {
    printf '%s%s%s\n' "$1" "$2" "$COLOR_RESET"
}

find_videos() {
    find . -type f ! -iname "${OUTPUT_PREFIX}*" \
        \( -iname "*.mp4" -o -iname "*.mkv" -o -iname "*.avi" \
        -o -iname "*.mov" -o -iname "*.flv" -o -iname "*.webm" \) \
        -print0
}

process_video() {
    local input="$1"
    local number="$2"
    local total="$3"
    local dir name output temp status

    if [[ $input == */* ]]; then
        dir=${input%/*}
    else
        dir="."
    fi
    name=${input##*/}
    output="$dir/${OUTPUT_PREFIX}${name}"

    if [[ -e $output ]]; then
        print_status "$COLOR_SKIP" "[$number/$total] 跳过（输出已存在）: $input"
        return
    fi

    print_status "$COLOR_PROGRESS" "[$number/$total] 压缩: $input"

    temp="${output%.*}.part.$$.${output##*.}"
    temp_path="$temp"

    ffmpeg -hide_banner \
        -nostdin -y \
        -threads 0 \
        -i "$input" \
        -c:v h264_nvenc \
        -pix_fmt yuv420p \
        -preset p7 \
        -cq 35 \
        -c:a copy "$temp"
    status=$?

    if (( status == 130 || status == 143 )); then
        on_signal "$status"
    fi

    if (( status != 0 )); then
        cleanup_temp
        print_status "$COLOR_ERROR" "  ！ffmpeg 处理失败: $input"
        return
    fi

    if ! mv -f -- "$temp" "$output"; then
        cleanup_temp
        print_status "$COLOR_ERROR" "  ！无法保存输出文件: $output"
        return
    fi

    temp_path=""
}

videos=()
mapfile -d '' videos < <(find_videos)

total=${#videos[@]}
for ((index = 0; index < total; index++)); do
    process_video "${videos[index]}" "$((index + 1))" "$total"
done
