"""重复另存自动跟随绑定（md5 指纹）回归。"""
import json
from pathlib import Path

from app.attachment_sync import _load_manual_aliases


def test_duplicate_save_follows_bound_sibling(tmp_path):
    manual = tmp_path
    # 两份内容完全相同的重复另存 + 一份未绑定文件
    (manual / "微信图片_A_已绑定.png").write_bytes(b"same-image-bytes")
    (manual / "微信图片_A_重复保存.png").write_bytes(b"same-image-bytes")
    (manual / "微信图片_B_未相关.png").write_bytes(b"other-content")
    (manual / "aliases.json").write_text(
        json.dumps({"微信图片_A_已绑定.png": 80}, ensure_ascii=False), encoding="utf-8")

    aliases = _load_manual_aliases(manual)

    # 重复保存自动继承同一绑定
    assert aliases["微信图片_A_重复保存.png"] == 80
    assert aliases["微信图片_A_已绑定.png"] == 80
    # 内容不同的文件不跟随
    assert "微信图片_B_未相关.png" not in aliases


def test_aliases_json_still_takes_priority(tmp_path):
    manual = tmp_path
    (manual / "pic.png").write_bytes(b"xxx")
    (manual / "aliases.json").write_text(json.dumps({"pic.png": "原始名.png"}), encoding="utf-8")
    aliases = _load_manual_aliases(manual)
    assert aliases["pic.png"] == "原始名.png"
