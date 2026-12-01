# FilePilot

面向个人资料管理场景的智能 Agent。第一阶段（当前）：让 Agent 拥有"眼睛"——
把文件系统状态转换成结构化数据，为后续 Tool Calling / Agent Loop 打基础。

## 目录结构

```
FilePilot/
├── app/
│   ├── __init__.py
│   ├── main.py                 # CLI 入口
│   └── tools/
│       ├── __init__.py
│       └── file_scanner.py     # 第一个 Agent 工具
├── tests/
│   └── test_file_scanner.py
├── workspace/
│   ├── input/                  # 测试文件
│   └── output/                 # 执行结果
├── scan.bat                    # 一键扫描（免 conda 激活）
├── test.bat                    # 一键跑测试
├── .env
├── .gitignore
├── requirements.txt
└── README.md
```

## 环境

```powershell
conda create -n filepilot python=3.11 -y
pip install -r requirements.txt
```

本机已建好该环境。注意：如果你的 PowerShell 未执行过 `conda init powershell`，
`conda activate filepilot` 会静默失效（`python` 仍指向 base）。直接用 `scan.bat` /
`test.bat` 即可，它们内部写死了 `envs\filepilot\python.exe` 的绝对路径。

## 使用

```powershell
cd "<项目目录>"

.\scan.bat                                  # 扫默认 workspace\input
.\scan.bat "D:\待整理"                       # 扫指定目录
.\scan.bat "D:\待整理" 500                   # 扫指定目录，最多返回 500 个文件
.\test.bat                                  # 跑测试
```

手动调用：

```powershell
& "python" -m app.main "workspace\input" --max-files 200
```

输出（示例）：

```json
{
    "file_count": 2,
    "truncated": true,
    "files": [
        {
            "name": "paper.pdf",
            "relative_path": "docs/paper.pdf",
            "extension": ".pdf",
            "size_bytes": 102400,
            "modified_at": "2026-12-01T10:00:00+08:00"
        }
    ]
}
```

## 设计约定

- **只读**：当前只读取文件元数据，不读内容、不移动、不删除、不重命名。
- **相对路径**：输出 `relative_path` 而非绝对路径，避免在模型上下文中暴露本机完整路径；
  后续文件操作由程序基于已授权的根目录拼接，提前为权限控制留空间。
- **边界安全**：跳过符号链接，不越过传入目录的边界；根目录本身是符号链接时直接拒绝。
- **资源控制**：`max_files`（默认 200）限制单次返回数量，触达上限立即停止遍历，
  而不是扫完再切。`truncated` 表示结果可能不完整——模型看到它为 `true` 时，
  应当选择继续翻页/缩小范围，而不是把当前结果当作全集。
- **`file_count` 语义**：本次返回的文件数量，**不等于**目录实际总文件数。
- **复合后缀**：`get_extension` 会把 `.tar.gz`、`.tar.zst` 这类归档后缀完整识别，
  而不是只取最后一段 `.gz`。

## 测试

```powershell
.\test.bat
```

覆盖：正常递归扫描、目录不存在、误传文件、`max_files` 截断、恰好等于上限不误报、
非法 `max_files`、复合后缀识别、扩展名边界（大小写 / 无扩展名 / 纯点文件 / 中间版本号）。
