find . -type f ! -iname "half_*" \( -iname "*.mp4" -o -iname "*.mkv" -o -iname "*.avi" -o -iname "*.mov" -o -iname "*.flv" -o -iname "*.webm" \) -print0 | while IFS= read -r -d '' f; do
    dir=$(dirname "$f")
    filename=$(basename "$f")
    out="$dir/half_$filename"

    if [ -e "$out" ]; then
        echo "跳过（输出已存在）: $f"
        continue
    fi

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
