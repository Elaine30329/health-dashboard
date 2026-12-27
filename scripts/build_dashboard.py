#!/usr/bin/env python3
"""把健康 JSON 加密后生成一个可独立打开的静态看板。

示例:
    ./build_dashboard.py \
        --data exports/health_2026-11-28_2026-12-27.json \
        --out dashboard/index.html

访问口令默认保存在项目目录的 dashboard_passphrase.txt（权限 600）。
这个口令不会写进 HTML，也不会进入公开仓库。
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import secrets
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from PIL import Image, ImageOps

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DATA = PROJECT_DIR / "exports" / "health_both.json"
DEFAULT_TEMPLATE = PROJECT_DIR / "dashboard_template.html"
DEFAULT_OUT = PROJECT_DIR / "dashboard" / "index.html"
DEFAULT_PASSPHRASE = PROJECT_DIR / "dashboard_passphrase.txt"
DEFAULT_AVATAR_DIR = PROJECT_DIR / "avatars"
ITERATIONS = 600_000
AAD = b"mi-health-dashboard-v1"


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def load_or_create_passphrase(path: Path) -> str:
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return text
        raise ValueError(f"口令文件为空：{path}")
    passphrase = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True)
    old_umask = os.umask(0o077)
    try:
        path.write_text(passphrase + "\n", encoding="utf-8")
    finally:
        os.umask(old_umask)
    os.chmod(path, 0o600)
    return passphrase


def encrypt(data: dict, passphrase: str) -> dict:
    salt = secrets.token_bytes(16)
    iv = secrets.token_bytes(12)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITERATIONS
    )
    key = kdf.derive(passphrase.encode("utf-8"))
    plaintext = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(iv, plaintext, AAD)
    return {
        "v": 1,
        "kdf": "PBKDF2-SHA256",
        "iter": ITERATIONS,
        "salt": b64url(salt),
        "iv": b64url(iv),
        "ct": b64url(ciphertext),
        "aad": AAD.decode("ascii"),
    }


def safely_embed_json(value: dict) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def normalize_dashboard_data(data: dict) -> dict:
    """兼容旧的单人 JSON；新版统一成 people 数组。"""
    if isinstance(data.get("people"), list) and data["people"]:
        people = data["people"]
    elif isinstance(data.get("days"), list):
        relative = data.get("relative") or {}
        people = [
            {
                "id": "relative",
                "name": relative.get("note") or "亲友",
                "uid": relative.get("uid"),
                "kind": "relative",
                "days": data["days"],
                "summary": data.get("summary") or {},
                "notes": data.get("notes") or [],
            }
        ]
    else:
        raise ValueError("数据里既没有 people 也没有 days")

    normalized_people = []
    for index, person in enumerate(people):
        days = person.get("days")
        if not isinstance(days, list):
            raise ValueError(f"第 {index + 1} 个人的 days 不是数组")
        normalized_people.append(
            {
                **person,
                "id": str(person.get("id") or f"person-{index + 1}"),
                "name": person.get("name") or ("我" if index == 0 else "亲友"),
                "days": days,
                "summary": person.get("summary") or {},
                "notes": person.get("notes") or [],
            }
        )

    return {
        "version": 2,
        "timezone": data.get("timezone", "Asia/Shanghai"),
        "generated_at": data.get("generated_at"),
        "range": data.get("range") or {},
        "people": normalized_people,
    }


def load_avatar_data_url(path: Path) -> str:
    """裁成方形贴纸头像，转成 WebP data URL。"""
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image).convert("RGBA")
        side = min(image.width, image.height)
        left = (image.width - side) // 2
        top = (image.height - side) // 2
        image = image.crop((left, top, left + side, top + side))
        image = image.resize((320, 320), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="WEBP", quality=88, method=6)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/webp;base64,{encoded}"


def attach_avatars(people: list[dict], avatar_dir: Path) -> list[str]:
    """按人物把本地头像嵌入加密数据；文件不存在则跳过。"""
    loaded = []
    for index, person in enumerate(people):
        name = str(person.get("name") or "").lower()
        keys = []
        if person.get("kind") == "self" or index == 0:
            keys.append("self")
        else:
            keys.append("relative")
        if "elaine" in name:
            keys.append("elaine")
        if "marcus" in name:
            keys.append("marcus")

        for key in dict.fromkeys(keys):
            for suffix in (".webp", ".png", ".jpg", ".jpeg"):
                path = avatar_dir / f"{key}{suffix}"
                if path.exists():
                    person["avatar"] = load_avatar_data_url(path)
                    loaded.append(path.name)
                    break
            else:
                continue
            break
    return loaded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成客户端加密的健康看板 HTML")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--passphrase-file", type=Path, default=DEFAULT_PASSPHRASE
    )
    parser.add_argument(
        "--avatar-dir", type=Path, default=DEFAULT_AVATAR_DIR,
        help="头像目录；按 self.webp / relative.webp 或 elaine.webp / marcus.webp 自动识别",
    )
    args = parser.parse_args(argv)

    data = normalize_dashboard_data(json.loads(args.data.read_text(encoding="utf-8")))
    if data.get("timezone") != "Asia/Shanghai":
        raise ValueError("健康数据时区应为 Asia/Shanghai")
    loaded_avatars = attach_avatars(data["people"], args.avatar_dir)

    passphrase = load_or_create_passphrase(args.passphrase_file)
    payload = encrypt(data, passphrase)
    template = args.template.read_text(encoding="utf-8")
    if "__PAYLOAD__" not in template:
        raise ValueError("模板中缺少 __PAYLOAD__ 占位符")

    html = template.replace("__PAYLOAD__", safely_embed_json(payload))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html, encoding="utf-8")
    os.chmod(args.out, 0o644)

    # GitHub Pages 辅助文件
    (args.out.parent / ".nojekyll").write_text("", encoding="utf-8")
    (args.out.parent / "robots.txt").write_text(
        "User-agent: *\nDisallow: /\n", encoding="utf-8"
    )

    print(f"看板已生成：{args.out}")
    print(f"访问口令文件：{args.passphrase_file}（权限 600）")
    print(
        f"数据范围：{data['range'].get('start')} ~ {data['range'].get('end')}，"
        f"{len(data['people'])} 人，每人 {len(data['people'][0]['days'])} 天"
    )
    print(f"头像：{', '.join(loaded_avatars) if loaded_avatars else '未找到'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"生成失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
