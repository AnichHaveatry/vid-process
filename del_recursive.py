import os
import pandas as pd

# 工作目录下的 CSV
csv_file = "video_report.csv"

# 允许的时长误差（秒）
DURATION_TOL_SEC = 1.5

# 读取 CSV
df = pd.read_csv(csv_file)

# 建立文件索引
# 键为 (所在目录, 文件名)：不同子目录下的同名文件不会互相覆盖，也不会被跨目录配对
files = {}

for _, row in df.iterrows():
    path = row["path"]

    files[(os.path.dirname(path), os.path.basename(path))] = {
        "path": path,
        "size_mb": float(row["size_mb"]),
        "duration_sec": float(row["duration_sec"])
    }


def file_ok(info):
    """文件确实存在且非空（CSV 只是扫描时的快照，磁盘状态可能已经变了）"""
    path = info["path"]
    return os.path.isfile(path) and os.path.getsize(path) > 0


def duration_ok(a, b):
    """两个文件时长一致；取不到时长（NaN）时一律视为不通过"""
    return abs(a["duration_sec"] - b["duration_sec"]) <= DURATION_TOL_SEC


deleted = []

# 遍历 half_xxx 文件
for (dirname, filename), info in list(files.items()):

    if not filename.startswith("half_"):
        continue

    # 去掉 half_ 得到原文件名
    original_name = filename[len("half_"):]

    # 只在同一目录下查找对应原文件
    key = (dirname, original_name)
    if key not in files:
        continue

    half_file = info
    original_file = files[key]

    # 两个文件都必须真实存在且非空，否则不动
    if not (file_ok(half_file) and file_ok(original_file)):
        print("=" * 60)
        print("跳过（文件缺失或为空）:")
        print(f"  {original_file['path']} : {original_file['size_mb']} MB")
        print(f"  {half_file['path']} : {half_file['size_mb']} MB")
        continue

    # 时长对不上，说明 half_ 很可能没有转码完整，不动
    if not duration_ok(half_file, original_file):
        print("=" * 60)
        print("跳过（时长不一致）:")
        print(f"  {original_file['path']} : {original_file['duration_sec']} 秒")
        print(f"  {half_file['path']} : {half_file['duration_sec']} 秒")
        continue

    # 比较大小，删除大的
    if half_file["size_mb"] > original_file["size_mb"]:
        delete_file = half_file
        keep_file = original_file
    else:
        delete_file = original_file
        keep_file = half_file

    print("=" * 60)
    print("发现匹配:")
    print(f"  {original_file['path']} : {original_file['size_mb']} MB")
    print(f"  {half_file['path']} : {half_file['size_mb']} MB")

    print(
        f"删除较大文件: {delete_file['path']} "
        f"({delete_file['size_mb']} MB)"
    )
    print(
        f"保留较小文件: {keep_file['path']} "
        f"({keep_file['size_mb']} MB)"
    )

    # 删除文件
    if os.path.exists(delete_file["path"]):
        os.remove(delete_file["path"])
        deleted.append(delete_file["path"])


print("\n处理完成")
print(f"删除文件数量: {len(deleted)}")



'''
这段代码的作用：

读取当前目录下的 `video_report.csv`，查找同一视频的原始版本和 `half_` 压缩版本，将 `half_xxx.mp4` 与对应的 `xxx.mp4` 配对，比较二者大小，并自动删除占用空间更大的文件，保留较小的版本。

主要流程：

1. 读取 CSV 文件
   - 加载 `video_report.csv`；
   - 获取每个视频的路径 (`path`) 和大小 (`size_mb`)。
2. 建立视频索引
   - 以 (所在目录, 文件名) 为索引，记录每个视频的位置、大小和时长。
3. 寻找对应视频
   - 查找所有以 `half_` 开头的视频；
   - 只在同一目录下匹配同名文件，例如：
     - `a.mp4` ↔ `half_a.mp4`
     - `b.mp4` ↔ `half_b.mp4`
   - 不同目录下的同名文件（如 `dir1/a.mp4` 与 `dir2/half_a.mp4`）不会被配对。
4. 校验与比较大小
   - 配对的两个文件必须都真实存在且非空，否则跳过；
   - 两者时长必须一致（容差 1 秒），否则视为转码不完整，跳过；
   - 校验通过后比较大小：
     - 如果 `half_xxx.mp4` 更大，则删除 `half_xxx.mp4`；
     - 如果 `xxx.mp4` 更大，则删除 `xxx.mp4`。
5. 执行删除
   - 删除较大的视频文件；
   - 输出删除和保留的信息；
   - 最后统计删除数量。
'''
