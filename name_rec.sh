find . -type f -name 'half_*' -print0 | while IFS= read -r -d '' file; do
    dir=$(dirname "$file")
    base=$(basename "$file")
    new_name="${base#half_}"
    target="$dir/$new_name"

    if [[ -e "$target" || -L "$target" ]]; then
        printf '检测到同名文件，跳过: %s（目标已存在: %s）\n' "$file" "$target"
        continue
    fi

    # 再次使用 no-clobber，避免检查后目标文件才出现时被覆盖。
    mv -n -- "$file" "$target"
done

# 递归删除所有子文件夹中的文件文件名前面的 half_ 前缀
