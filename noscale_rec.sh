find_videos() {
    find . -type f ! -iname "half_*" \( -iname "*.mp4" -o -iname "*.mkv" -o -iname "*.avi" -o -iname "*.mov" -o -iname "*.flv" -o -iname "*.webm" \) -print0
}

total=$(( $(find_videos | tr -cd '\0' | wc -c) ))
index=0

find_videos | while IFS= read -r -d '' f; do
    index=$((index + 1))
    dir=$(dirname "$f")
    filename=$(basename "$f")
    out="$dir/half_$filename"

    if [ -e "$out" ]; then
        echo "[$index/$total] 跳过（输出已存在）: $f"
        continue
    fi

    echo "[$index/$total] 压缩: $f"
    ffmpeg -hide_banner \
        -nostdin -y \
        -threads 0 \
        -i "$f" \
        -c:v h264_nvenc \
        -pix_fmt yuv420p \
        -preset p7 \
        -cq 35 \
        -c:a copy "$out"
done
