#!/usr/bin/env bash
#
# 递归重新编码视频；超过目标面积时，从简单的整数比 p/q 中选择缩放比例。
# 筛选条件：宽高可整除、缩放后宽高为偶数、面积不超过目标的 1%。
# 候选按“面积误差 + 比例复杂度”评分，不缩放也作为候选参与比较。
# 用法：./auto_scale_rec.sh [目录]
#
set -u

WORK_DIR="${1:-.}"

TARGET_GM=1440
MAX_Q=8
COMPLEXITY_PENALTY=10
OUTPUT_PREFIX="half_"
NVENC_PRESET="p7"
NVENC_CQ=35
TARGET_AREA=$((TARGET_GM * TARGET_GM))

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
    find "$WORK_DIR" -type f ! -iname "${OUTPUT_PREFIX}*" \
        \( -iname "*.mp4" -o -iname "*.mkv" -o -iname "*.avi" \
        -o -iname "*.mov" -o -iname "*.flv" -o -iname "*.webm" \) \
        -print0
}

# 输出宽高的几何平均值（等效分辨率）。
geometric_mean() {
    awk -v w="$1" -v h="$2" 'BEGIN { printf "%.0f", sqrt(w * h) }'
}

# 输出缩放系数 "p q"；不需要缩放时无输出。
choose_scale() {
    awk \
        -v w="$1" \
        -v h="$2" \
        -v target="$TARGET_AREA" \
        -v max_q="$MAX_Q" \
        -v penalty="$COMPLEXITY_PENALTY" '
    BEGIN {
        area = w * h
        if (area <= target) exit

        best_p = 1
        best_q = 1
        best_score = (area - target) / target * 1000

        for (q = 2; q <= max_q; q++) {
            for (p = 1; p < q; p++) {
                if ((p * w) % q != 0 || (p * h) % q != 0) continue

                nw = int(p * w / q / 2) * 2
                nh = int(p * h / q / 2) * 2
                scaled_area = nw * nh
                if (nw < 2 || nh < 2 || scaled_area > target * 1.01) continue

                error = (scaled_area - target) / target
                if (error < 0) error = -error
                score = error * 1000 + penalty * q

                if (score < best_score) {
                    best_score = score
                    best_p = p
                    best_q = q
                }
            }
        }

        if (best_q > 1) print best_p, best_q
    }'
}

configure_scaling() {
    local w="$1"
    local h="$2"
    local p q nw nh input_gm output_gm

    SCALE_ARGS=()
    SCALE_DESC="不缩放 [分辨率读取失败]"

    if [[ ! $w =~ ^[0-9]+$ || ! $h =~ ^[0-9]+$ ]] ||
        ((w == 0 || h == 0)); then
        return
    fi

    input_gm=$(geometric_mean "$w" "$h")
    if ((w * h <= TARGET_AREA)); then
        SCALE_DESC="不缩放 [${w}x${h}, 等效 $input_gm <= $TARGET_GM]"
        return
    fi

    read -r p q < <(choose_scale "$w" "$h")
    if [[ -z ${p:-} || -z ${q:-} ]]; then
        SCALE_DESC="不缩放 [${w}x${h}, 等效 $input_gm，没有合适的简单整数比]"
        return
    fi

    nw=$((w * p / q / 2 * 2))
    nh=$((h * p / q / 2 * 2))
    output_gm=$(geometric_mean "$nw" "$nh")
    SCALE_ARGS=(-vf "scale=trunc(iw*${p}/${q}/2)*2:trunc(ih*${p}/${q}/2)*2")
    SCALE_DESC="缩放 ${w}x${h} → ${nw}x${nh} (系数 ${p}/${q}, 等效 ${input_gm} → ${output_gm})"
}

process_video() {
    local input="$1"
    local number="$2"
    local total="$3"
    local dir name output dimensions temp status w h

    if [[ $input == */* ]]; then
        dir=${input%/*}
    else
        dir="."
    fi
    name=${input##*/}
    output="$dir/${OUTPUT_PREFIX}${name}"

    if [[ -e $output ]]; then
        print_status "$COLOR_SKIP" "[$number/$total] 跳过      $input  （输出已存在: $output）"
        return
    fi

    dimensions=$(ffprobe -v error -select_streams v:0 \
        -show_entries stream=width,height -of csv=p=0 "$input" 2>/dev/null)
    IFS=, read -r w h <<< "$dimensions"
    configure_scaling "$w" "$h"

    print_status "$COLOR_PROGRESS" \
        "[$number/$total] 压缩      $SCALE_DESC  $input"

    temp="${output%.*}.part.$$.${output##*.}"
    temp_path="$temp"

    ffmpeg -hide_banner \
        -nostdin -y \
        -threads 0 \
        -i "$input" \
        ${SCALE_ARGS[@]+"${SCALE_ARGS[@]}"} \
        -c:v h264_nvenc \
        -pix_fmt yuv420p \
        -preset "$NVENC_PRESET" \
        -cq "$NVENC_CQ" \
        -c:a copy "$temp"
    status=$?

    if ((status == 130 || status == 143)); then
        on_signal "$status"
    fi

    if ((status != 0)); then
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

printf '工作目录           : %s\n' "$WORK_DIR"
printf '目标等效分辨率     : sqrt(宽*高) ≈ %s，像素数 > %s 才缩放\n' \
    "$TARGET_GM" "$TARGET_AREA"
printf '整数比分母上限     : %s，复杂度惩罚 = %s\n\n' \
    "$MAX_Q" "$COMPLEXITY_PENALTY"

videos=()
mapfile -d '' videos < <(find_videos)

total=${#videos[@]}
for ((index = 0; index < total; index++)); do
    process_video "${videos[index]}" "$((index + 1))" "$total"
done
