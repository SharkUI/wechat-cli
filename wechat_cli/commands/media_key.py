"""media-key 命令 — 只读提取微信 4.x 图片 .dat 解密 key"""

import json
import hashlib
import os
import platform
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime

import click

from ..core.config import KEYS_FILE, STATE_DIR
from ..core.context import AppContext
from ..core.messages import _is_safe_msg_table_name


_V4_HEADERS = (b"\x07\x08\x56\x31", b"\x07\x08\x56\x32")
_KEY_RE = re.compile(r"IMAGE_V4_AES_KEY=([0-9a-fA-F]{32})")


@click.command("media-key")
@click.option("--sample", default=None, help="指定一个微信 4.x 图片 .dat 样本")
@click.option("--pid", default=None, type=int, help="指定 WeChat PID（默认自动查找）")
@click.option("--timeout", "timeout_seconds", default=180, show_default=True, help="扫描超时时间（秒）")
@click.option("--deep", is_flag=True, help="扩大内存候选偏移范围，速度更慢但覆盖更广")
@click.option("--force", is_flag=True, help="已有 key 时仍重新扫描")
@click.option("--config", "config_path", default=None, help="config.json 路径（默认自动查找）")
def media_key(sample, pid, timeout_seconds, deep, force, config_path):
    """只读扫描微信内存，提取图片 .dat 解密 key。

    安全边界：
      - 不重签微信
      - 不注入/不 hook
      - 不修改微信 App、微信数据库或微信数据目录
      - 只写入 ~/.wechat-cli/all_keys.json
    """
    if platform.system().lower() != "darwin":
        raise click.ClickException("media-key 目前仅支持 macOS 微信 4.x")

    app = AppContext(config_path)
    existing = _existing_media_key(app)
    if existing and not force:
        click.echo(f"已存在图片 key: {existing}")
        click.echo("使用 --force 重新扫描")
        return

    click.echo("WeChat CLI media-key")
    click.echo("=" * 40)
    click.echo("[只读模式] 不重签、不注入、不修改微信目录。")

    sample_path = os.path.abspath(sample) if sample else _find_v4_dat_sample(app)
    if not sample_path:
        raise click.ClickException(
            "未找到微信 4.x 图片 .dat 样本。\n"
            "请先在微信里打开过一张图片，或用 --sample 指定 msg/attach/.../Img/*.dat"
        )

    scanner = _ensure_macos_scanner()
    click.echo(f"[+] 样本: {sample_path}")
    click.echo(f"[+] 扫描器: {scanner}")

    cmd = [scanner, sample_path]
    if pid:
        cmd.append(str(pid))
    if deep:
        cmd.append("--deep")
    try:
        result = _run_scanner(cmd, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        raise click.ClickException(f"图片 key 扫描超时（{timeout_seconds}s）")
    except PermissionError:
        raise click.ClickException(f"无法执行扫描器: {scanner}\n请确认有执行权限")

    if result.stdout:
        click.echo(result.stdout.rstrip())
    if result.stderr:
        click.echo(result.stderr.rstrip(), err=True)

    combined = (result.stdout or "") + "\n" + (result.stderr or "")
    if "task_for_pid" in combined:
        raise click.ClickException(
            "task_for_pid 失败：当前权限不允许读取微信进程内存。\n"
            "media-key 不会自动重签微信；如果你不想再碰签名，这里直接停止即可。"
        )
    if result.returncode != 0:
        raise click.ClickException(f"图片 key 扫描失败，退出码: {result.returncode}")

    match = _KEY_RE.search(combined)
    if not match:
        raise click.ClickException("未找到可验证的图片 key")

    key = match.group(1).lower()
    _save_media_key(key, sample_path)
    click.echo(f"\n[+] 图片 key 已保存到: {KEYS_FILE}")
    click.echo("[+] 重新启动 wechat-cli web 后，新版 .dat 图片会尝试自动解码。")


def _existing_media_key(app):
    media = _raw_media_config()
    if isinstance(media, dict):
        key = media.get("image_v4_aes_key")
        if isinstance(key, str) and re.fullmatch(r"[0-9a-fA-F]{32}", key):
            return key.lower()
    return ""


def _raw_media_config():
    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    media = data.get("_media")
    return media if isinstance(media, dict) else {}


def _run_scanner(cmd, timeout):
    click.echo(f"[+] 开始只读扫描微信内存，最长等待 {timeout} 秒...")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    start = time.time()
    while proc.poll() is None:
        if time.time() - start > timeout:
            proc.kill()
            stdout, stderr = proc.communicate()
            raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr)
        elapsed = int(time.time() - start)
        if elapsed > 0 and elapsed % 15 == 0:
            click.echo(f"    仍在扫描... {elapsed}s")
            time.sleep(1)
        else:
            time.sleep(0.5)
    stdout, stderr = proc.communicate()
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _find_v4_dat_sample(app):
    click.echo("[+] 正在定位最近的微信 4.x 图片 .dat 样本...")
    sample = _find_v4_dat_sample_from_messages(app)
    if sample:
        return sample
    click.echo("[+] 消息数据库未定位到样本，回退到文件目录快速查找...")
    return _find_v4_dat_sample_from_files(app.db_dir)


def _find_v4_dat_sample_from_messages(app):
    base = os.path.dirname(app.db_dir)
    for rel_key in app.msg_db_keys:
        path = app.cache.get(rel_key)
        if not path:
            continue
        with closing(sqlite3.connect(path)) as conn:
            table_to_username = _table_to_username(conn)
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
            ).fetchall()
            for (table_name,) in rows:
                if not _is_safe_msg_table_name(table_name):
                    continue
                username = table_to_username.get(table_name)
                if not username:
                    continue
                try:
                    messages = conn.execute(
                        f"""
                        SELECT create_time, packed_info_data
                        FROM [{table_name}]
                        WHERE (local_type & 0xFFFFFFFF) = 3
                          AND packed_info_data IS NOT NULL
                        ORDER BY create_time DESC
                        LIMIT 30
                        """
                    ).fetchall()
                except sqlite3.Error:
                    continue
                for create_time, packed in messages:
                    media_id = _packed_media_id(packed)
                    if not media_id:
                        continue
                    month = datetime.fromtimestamp(create_time).strftime("%Y-%m")
                    chat_hash = hashlib.md5(username.encode()).hexdigest()
                    img_dir = os.path.join(base, "msg", "attach", chat_hash, month, "Img")
                    for suffix in (".dat", "_t.dat", "_h.dat"):
                        candidate = os.path.join(img_dir, f"{media_id}{suffix}")
                        if _is_v4_dat(candidate):
                            return candidate
    return None


def _table_to_username(conn):
    result = {}
    try:
        usernames = [row[0] for row in conn.execute("SELECT user_name FROM Name2Id").fetchall()]
    except sqlite3.Error:
        return result
    for username in usernames:
        if username:
            result[f"Msg_{hashlib.md5(username.encode()).hexdigest()}"] = username
    return result


def _packed_media_id(packed):
    if not packed:
        return ""
    match = re.search(rb"[0-9a-f]{32}", packed)
    return match.group(0).decode("ascii") if match else ""


def _is_v4_dat(path):
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as f:
            return f.read(4) in _V4_HEADERS
    except OSError:
        return False


def _find_v4_dat_sample_from_files(db_dir):
    base = os.path.dirname(db_dir)
    attach_dir = os.path.join(base, "msg", "attach")
    if not os.path.isdir(attach_dir):
        return None

    for root, _, files in os.walk(attach_dir):
        if os.path.basename(root) != "Img":
            continue
        for name in files:
            if not name.endswith(".dat"):
                continue
            path = os.path.join(root, name)
            if _is_v4_dat(path):
                return path
    return None


def _ensure_macos_scanner():
    machine = platform.machine()
    if machine not in ("arm64", "x86_64"):
        raise click.ClickException(f"不支持的 macOS 架构: {machine}")
    name = f"find_img_key_macos.{machine}"

    package_bin = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")
    bundled = os.path.join(package_bin, name)
    if os.path.isfile(bundled) and os.access(bundled, os.X_OK):
        return bundled

    source = os.path.join(package_bin, "find_img_key_macos.c")
    if not os.path.isfile(source):
        raise click.ClickException(f"找不到扫描器源码: {source}")

    out_dir = os.path.join(STATE_DIR, "bin")
    os.makedirs(out_dir, exist_ok=True)
    output = os.path.join(out_dir, name)
    if (
        os.path.isfile(output)
        and os.access(output, os.X_OK)
        and os.path.getmtime(output) >= os.path.getmtime(source)
    ):
        return output

    click.echo("[+] 首次使用，正在编译只读图片 key 扫描器...")
    result = subprocess.run(
        ["cc", "-O2", "-o", output, source, "-framework", "Foundation"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise click.ClickException(
            "编译图片 key 扫描器失败。\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
    os.chmod(output, 0o755)
    return output


def _save_media_key(key, sample_path):
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    data.setdefault("_media", {})
    data["_media"].update({
        "image_v4_aes_key": key,
        "source": "media-key memory scan",
        "sample": sample_path,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    })
    tmp = KEYS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, KEYS_FILE)
