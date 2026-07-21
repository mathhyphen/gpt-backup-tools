#!/usr/bin/env python3
"""图片加密外置模块(阶段三)

把备份的图片加密成 .enc,存到 assets 仓库(public, 不开 Pages)。
- 内容寻址:sha256 哈希做文件名,相同图片自动去重
- AES-256-GCM 加密,与文字同一密钥派生
- 浏览器跨仓 fetch raw.githubusercontent.com(已验证 CORS: *)
- 文件名 img/{hash}.{ext}.enc,扩展名给浏览器做 mime 提示

被 publish.py 调用,不单独运行。
"""
from __future__ import annotations

import hashlib
import secrets
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# ============ 配置(可用环境变量覆盖) ============
import os

ASSETS_REPO = os.environ.get(
    "CHATGPT_ASSETS_REPO", "https://github.com/mathhyphen/chatgpt-backup-assets.git"
)
# raw.githubusercontent.com 的 base,浏览器从这里 fetch
ASSETS_RAW_BASE = os.environ.get(
    "CHATGPT_ASSETS_RAW",
    "https://raw.githubusercontent.com/mathhyphen/chatgpt-backup-assets/main",
)
# ================================================

MIME_MAP = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "svg": "image/svg+xml",
}


def mime_for_ext(ext: str) -> str:
    """扩展名 -> mime type,未知默认 png。"""
    return MIME_MAP.get(ext.lower().lstrip("."), "image/png")


def asset_id_for(image_path: Path) -> tuple[str, bytes, str]:
    """读图片,算 sha256,返回 (asset_id, 原始字节, ext)。

    asset_id = "{sha256hex}.{ext}",内容寻址:相同图片 = 相同 id = 去重。
    """
    data = image_path.read_bytes()
    h = hashlib.sha256(data).hexdigest()
    ext = image_path.suffix.lower().lstrip(".") or "png"
    return f"{h}.{ext}", data, ext


def encrypt_bytes(plaintext: bytes, key: bytes) -> bytes:
    """AES-256-GCM 加密。返回 IV(12) + ciphertext(含 tag)。与浏览器 Web Crypto 对应。"""
    iv = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(iv, plaintext, None)
    return iv + ct


def process_image(
    image_path: Path, key: bytes, assets_work_dir: Path
) -> str | None:
    """加密一张图片到 assets 工作目录。返回 asset_id(已存在则跳过=去重)。

    image_path: 图片的绝对路径
    key: PBKDF2 派生的 256 位密钥
    assets_work_dir: assets 仓库的本地工作目录

    返回: asset_id(如 "a1b2c3....png")或 None(文件不存在)
    """
    if not image_path.exists():
        return None
    asset_id, data, ext = asset_id_for(image_path)
    enc_path = assets_work_dir / "img" / f"{asset_id}.enc"
    # 去重:已存在就跳过加密(内容相同才会命中)
    if not enc_path.exists():
        enc_path.parent.mkdir(parents=True, exist_ok=True)
        enc = encrypt_bytes(data, key)
        enc_path.write_bytes(enc)
    return asset_id


def asset_url(asset_id: str) -> str:
    """浏览器 fetch 的完整 URL。"""
    return f"{ASSETS_RAW_BASE}/img/{asset_id}.enc"


def collect_img_srcs(html: str) -> list[str]:
    """从 HTML 片段里收集所有 <img src="..."> 的 src 值。"""
    import re

    return re.findall(r'<img[^>]+src="([^"]+)"', html)
