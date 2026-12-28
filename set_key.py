"""交互式保存 DeepSeek API key 到同目录 .deepseek.key（不回显、不进命令行历史）。"""
import getpass
import sys
from pathlib import Path

key = getpass.getpass("粘贴 DeepSeek API key (sk-...): ").strip()
if not key:
    print("空输入，未写入")
    sys.exit(1)
path = Path(__file__).resolve().parent / ".deepseek.key"
path.write_text(key, encoding="utf-8")
print(f"已写入 {path}（长度 {len(key)}）")
