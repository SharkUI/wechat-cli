"""Local Web UI for browsing WeChat CLI data."""

import base64
import json
import hashlib
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import webbrowser
from contextlib import closing
from datetime import datetime
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import click
from Crypto.Cipher import AES

from .core.contacts import get_contact_full, get_contact_names, get_group_members, get_self_username
from .core.context import AppContext
from .core.messages import (
    MSG_TYPE_FILTERS,
    MSG_TYPE_NAMES,
    collect_chat_history,
    collect_chat_search,
    decompress_content,
    format_msg_type,
    _format_message_text,
    _is_safe_msg_table_name,
    _load_name2id_maps,
    _resolve_sender_label,
    parse_time_range,
    resolve_chat_context,
    search_all_messages,
    validate_pagination,
    _candidate_page_size,
    _page_ranked_entries,
)


WEB_ROOT = Path(__file__).resolve().parent / "web"
_MEDIA_ID_RE = re.compile(rb"[0-9a-f]{32}")
_ALLOWED_MEDIA_ROOTS = ("msg", "cache", "temp")
_IMAGE_FORMATS = [
    ("jpg", b"\xff\xd8\xff"),
    ("png", b"\x89PNG"),
    ("gif", b"GIF8"),
    ("tiff", b"II*\x00"),
    ("webp", b"RIFF"),
    ("heic", b"\x00\x00\x00"),
]
_V4_FORMAT_KEYS = {
    b"\x07\x08\x56\x31": b"cfcd208495d565ef",
    b"\x07\x08\x56\x32": b"0000000000000000",
}
_V4_DEFAULT_XOR_KEY = 0x37


def _encode_cursor(payload):
    body = json.dumps({"v": 1, **payload}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def _decode_cursor(cursor):
    if not cursor:
        return {}
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        raise ValueError("cursor 无效")
    if not isinstance(data, dict) or data.get("v") != 1:
        raise ValueError("cursor 无效")
    return data


def _envelope(items, next_cursor=None, order=""):
    return {
        "items": items,
        "next_cursor": next_cursor,
        "count": len(items),
        "order": order,
    }


def _page_after_cursor(items, limit, cursor, key_fn, cursor_fn):
    start = 0
    if cursor:
        marker = _decode_cursor(cursor)
        for index, item in enumerate(items):
            if key_fn(item) > key_fn(marker):
                start = index
                break
        else:
            start = len(items)
    page = items[start:start + limit]
    next_cursor = cursor_fn(page[-1]) if len(page) == limit else None
    return page, next_cursor


def _content_hash(*parts):
    normalized = "\x1f".join("" if part is None else str(part) for part in parts)
    return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _media_token(path):
    return hashlib.sha256(os.path.abspath(path).encode("utf-8")).hexdigest()[:24]


def _mime_for_path(path):
    guessed = mimetypes.guess_type(path)[0]
    if guessed and guessed != "image/jpeg":
        return guessed
    with open(path, "rb") as f:
        head = f.read(64)
    if _valid_jpeg(head, partial=True):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"GIF8"):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "image/heic"
    return "application/octet-stream"


def _is_safe_media_path(app, path):
    if not path:
        return False
    real = os.path.realpath(path)
    cache_dir = os.path.realpath(_decoded_image_dir())
    if real.startswith(cache_dir + os.sep) and os.path.isfile(real):
        return True
    base = os.path.realpath(os.path.dirname(app.db_dir))
    if not real.startswith(base + os.sep):
        return False
    try:
        rel = os.path.relpath(real, base)
    except ValueError:
        return False
    return rel.split(os.sep, 1)[0] in _ALLOWED_MEDIA_ROOTS and os.path.isfile(real)


def _register_media(app, path):
    if not _is_safe_media_path(app, path):
        return None
    if not hasattr(app, "web_media"):
        app.web_media = {}
    real = os.path.realpath(path)
    token = _media_token(real)
    app.web_media[token] = real
    return token


def _resolve_cached_media(app, token):
    cache_dir = _decoded_image_dir()
    if not os.path.isdir(cache_dir):
        return None
    for root, _, files in os.walk(cache_dir):
        for name in files:
            path = os.path.join(root, name)
            if _media_token(path) == token and _is_safe_media_path(app, path) and _cached_image_is_valid(path):
                _register_media(app, path)
                return path
    return None


def _cached_image_is_valid(path):
    try:
        with open(path, "rb") as f:
            return bool(_image_ext(f.read()))
    except OSError:
        return False


def _packed_media_id(packed):
    if not packed:
        return ""
    match = _MEDIA_ID_RE.search(packed)
    return match.group(0).decode("ascii") if match else ""


def _find_image_files(app, chat_username, create_time, packed):
    media_id = _packed_media_id(packed)
    if not media_id:
        return []
    month = datetime.fromtimestamp(create_time).strftime("%Y-%m")
    chat_hash = hashlib.md5(chat_username.encode()).hexdigest()
    img_dir = os.path.join(os.path.dirname(app.db_dir), "msg", "attach", chat_hash, month, "Img")
    candidates = [
        os.path.join(img_dir, f"{media_id}.jpg"),
        os.path.join(img_dir, f"{media_id}.png"),
        os.path.join(img_dir, f"{media_id}.webp"),
        os.path.join(img_dir, f"{media_id}_t.jpg"),
        os.path.join(img_dir, f"{media_id}_t.png"),
        os.path.join(img_dir, f"{media_id}_t.webp"),
        os.path.join(img_dir, f"{media_id}.dat"),
        os.path.join(img_dir, f"{media_id}_t.dat"),
        os.path.join(img_dir, f"{media_id}_h.dat"),
    ]
    return [path for path in candidates if _is_safe_media_path(app, path)]


def _find_cache_thumb(app, chat_username, local_id, create_time):
    month = datetime.fromtimestamp(create_time).strftime("%Y-%m")
    chat_hash = hashlib.md5(chat_username.encode()).hexdigest()
    thumb_dir = os.path.join(os.path.dirname(app.db_dir), "cache", month, "Message", chat_hash, "Thumb")
    if not os.path.isdir(thumb_dir):
        return None
    expected = f"{local_id}_{create_time}_thumb"
    for ext in (".jpg", ".png", ".webp"):
        candidate = os.path.join(thumb_dir, expected + ext)
        if _is_safe_media_path(app, candidate):
            return candidate
    prefix = f"{local_id}_"
    for name in os.listdir(thumb_dir):
        if name.startswith(prefix) and name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            candidate = os.path.join(thumb_dir, name)
            if _is_safe_media_path(app, candidate):
                return candidate
    return None


def _decode_plain_or_xor_image(source_path, output_dir, aes_key_hex=""):
    with open(source_path, "rb") as f:
        data = f.read()
    decoded_v4 = _decode_v4_image(data, aes_key_hex=aes_key_hex)
    if decoded_v4:
        decoded, ext = decoded_v4
        return _write_decoded_image(source_path, output_dir, decoded, ext)

    for ext, magic in _IMAGE_FORMATS:
        if data.startswith(magic) and _image_ext(data):
            return source_path
        if len(data) >= len(magic):
            key = data[0] ^ magic[0]
            if all((data[i] ^ key) == magic[i] for i in range(len(magic))):
                decoded = bytes(byte ^ key for byte in data)
                real_ext = _image_ext(decoded)
                if real_ext:
                    return _write_decoded_image(source_path, output_dir, decoded, real_ext)
    return None


def _write_decoded_image(source_path, output_dir, decoded, ext):
    out = os.path.join(output_dir, f"{Path(source_path).stem}.{ext}")
    os.makedirs(output_dir, exist_ok=True)
    if os.path.exists(out):
        try:
            with open(out, "rb") as f:
                cached = f.read()
            if _image_ext(cached):
                return out
        except OSError:
            pass
    with open(out, "wb") as f:
        f.write(decoded)
    return out


def _decode_v4_image(data, aes_key_hex=""):
    if len(data) < 15:
        return None
    default_key = _V4_FORMAT_KEYS.get(data[:4])
    if not default_key:
        return None
    aes_len = int.from_bytes(data[6:10], "little", signed=False)
    xor_len = int.from_bytes(data[10:14], "little", signed=False)
    file_data = data[15:]
    if not file_data:
        return None

    aes_len0 = (aes_len // AES.block_size) * AES.block_size + AES.block_size
    aes_len0 = min(aes_len0, len(file_data))
    aes_len0 -= aes_len0 % AES.block_size

    result = bytearray()
    keys = []
    if aes_key_hex:
        try:
            decoded_key = bytes.fromhex(aes_key_hex)
            if len(decoded_key) in (16, 24, 32):
                keys.append(decoded_key)
        except ValueError:
            pass
    keys.append(default_key)

    for aes_key in keys:
        result = bytearray()
        if aes_len0:
            try:
                decrypted = AES.new(aes_key, AES.MODE_ECB).decrypt(file_data[:aes_len0])
            except ValueError:
                continue
            result.extend(decrypted[:aes_len] if len(decrypted) > aes_len else decrypted)

        middle_start = aes_len0
        middle_end = max(middle_start, len(file_data) - xor_len)
        if middle_start < middle_end:
            result.extend(file_data[middle_start:middle_end])

        if xor_len > 0 and middle_end < len(file_data):
            xor_data = file_data[middle_end:]
            xor_key = _detect_v4_xor_key(xor_data)
            result.extend(byte ^ xor_key for byte in xor_data)

        decoded = bytes(result)
        ext = _image_ext(decoded)
        if ext:
            return decoded, ext
    return None


def _detect_v4_xor_key(xor_data):
    if len(xor_data) >= 2:
        jpg_key_0 = xor_data[-2] ^ 0xFF
        jpg_key_1 = xor_data[-1] ^ 0xD9
        if jpg_key_0 == jpg_key_1:
            return jpg_key_0
    return _V4_DEFAULT_XOR_KEY


def _image_ext(data):
    if _valid_jpeg(data):
        return "jpg"
    if _valid_png(data):
        return "png"
    if data.startswith(b"GIF8") and data.rstrip().endswith(b";"):
        return "gif"
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        size = int.from_bytes(data[4:8], "little", signed=False) + 8
        if size <= len(data):
            return "webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "heic"
    if data.startswith(b"II*\x00") or data.startswith(b"MM\x00*"):
        return "tiff"
    if data.startswith(b"BM") and len(data) >= 10:
        size = int.from_bytes(data[2:6], "little", signed=False)
        pixel_offset = int.from_bytes(data[10:14], "little", signed=False) if len(data) >= 14 else 0
        if size == len(data) and 14 <= pixel_offset < len(data):
            return "bmp"
    return ""


def _valid_jpeg(data, partial=False):
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return False
    pos = 2
    saw_frame = False
    while pos < len(data):
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data):
            return bool(partial)
        marker = data[pos]
        pos += 1
        if marker == 0x00:
            return False
        if marker == 0xD9:
            return saw_frame or partial
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if marker == 0xDA:
            return data.rstrip().endswith(b"\xff\xd9") or partial
        if marker < 0xC0 or marker > 0xFE or marker in (0xD8,):
            return False
        if pos + 2 > len(data):
            return bool(partial)
        seg_len = int.from_bytes(data[pos:pos + 2], "big", signed=False)
        if seg_len < 2:
            return False
        pos += seg_len
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            saw_frame = True
    return False


def _valid_png(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    return b"IEND" in data[-32:]


def _xml_aes_key(content):
    if not isinstance(content, str):
        return ""
    match = re.search(r'aeskey="([0-9a-fA-F]{32,64})"', content)
    return match.group(1) if match else ""


def _image_payload(app, chat_username, local_id, create_time, packed, content=""):
    files = _find_image_files(app, chat_username, create_time, packed)
    cache_thumb = _find_cache_thumb(app, chat_username, local_id, create_time)
    decoded = None
    output_dir = _decoded_image_dir()
    media = _media_config(app)
    stored_key = media.get("image_v4_aes_key", "") if isinstance(media, dict) else ""
    xml_key = _xml_aes_key(content)
    aes_key = stored_key or xml_key

    for path in ([cache_thumb] if cache_thumb else []) + files:
        if not path:
            continue
        decoded = _decode_plain_or_xor_image(path, output_dir, aes_key_hex=aes_key)
        if decoded:
            break

    source = decoded or cache_thumb or (files[0] if files else None)
    token = _register_media(app, source) if source else None
    return {
        "type": "image",
        "available": bool(token),
        "previewable": bool(decoded or cache_thumb),
        "url": f"/api/media/{token}" if token else "",
        "filename": os.path.basename(source) if source else "",
        "source_path": source or "",
        "candidates": [os.path.basename(path) for path in files],
        "note": "" if (decoded or cache_thumb) else ("已找到本地图片文件，但当前格式需要额外解码" if files else "未找到本地图片文件"),
    }


def _media_config(app):
    if hasattr(app, "web_media_config"):
        return app.web_media_config
    media = {}
    keys_file = getattr(app, "keys_file", "")
    if keys_file:
        try:
            with open(keys_file, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data.get("_media"), dict):
                media = data["_media"]
        except (OSError, json.JSONDecodeError):
            media = {}
    app.web_media_config = media
    return media


def _decoded_image_dir():
    env_dir = os.environ.get("WECHAT_CLI_WEB_IMAGE_CACHE", "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    cwd_dir = os.path.join(os.getcwd(), ".wechat-cli-web-cache", "images")
    return os.path.abspath(cwd_dir)


def _history_items(app, chat_ctx, names, start_ts=None, end_ts=None, limit=80, offset=0, msg_type_filter=None, resolve_media=True):
    collected = []
    failures = []
    candidate_limit = _candidate_page_size(limit, offset)
    batch_size = min(candidate_limit, 500)

    for table_ctx in _iter_table_contexts_for_web(chat_ctx):
        try:
            with closing(sqlite3.connect(table_ctx["db_path"])) as conn:
                id_to_username = _load_name2id_maps(conn)
                fetch_offset = 0
                before = len(collected)
                while len(collected) - before < candidate_limit:
                    rows = _query_message_rows(
                        conn,
                        table_ctx["table_name"],
                        start_ts=start_ts,
                        end_ts=end_ts,
                        limit=batch_size,
                        offset=fetch_offset,
                        msg_type_filter=msg_type_filter,
                    )
                    if not rows:
                        break
                    fetch_offset += len(rows)
                    for row in rows:
                        try:
                            item = _build_history_item(app, row, table_ctx, names, id_to_username, resolve_media)
                            collected.append((item["timestamp"], item))
                        except Exception as exc:
                            failures.append(f"local_id={row[0]}: {exc}")
                        if len(collected) - before >= candidate_limit:
                            break
                    if len(rows) < batch_size:
                        break
        except Exception as exc:
            failures.append(f"{table_ctx['db_path']}: {exc}")

    paged = _page_ranked_entries(collected, limit, offset)
    return [item for _, item in paged], failures


def _query_message_rows(conn, table_name, start_ts=None, end_ts=None, limit=80, offset=0, msg_type_filter=None):
    if not _is_safe_msg_table_name(table_name):
        raise ValueError(f"非法消息表名: {table_name}")
    clauses = []
    params = []
    if start_ts is not None:
        clauses.append("create_time >= ?")
        params.append(start_ts)
    if end_ts is not None:
        clauses.append("create_time <= ?")
        params.append(end_ts)
    if msg_type_filter is not None:
        base_type = msg_type_filter[0]
        clauses.append("(local_type & 0xFFFFFFFF) = ?")
        params.append(base_type)
        if len(msg_type_filter) > 1:
            clauses.append("((local_type >> 32) & 0xFFFFFFFF) = ?")
            params.append(msg_type_filter[1])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT local_id, local_type, create_time, real_sender_id, message_content,
               WCDB_CT_message_content, packed_info_data
        FROM [{table_name}]
        {where_sql}
        ORDER BY create_time DESC
        LIMIT ? OFFSET ?
    """
    return conn.execute(sql, (*params, limit, offset)).fetchall()


def _iter_table_contexts_for_web(ctx):
    tables = ctx.get("message_tables") or []
    if not tables and ctx.get("db_path") and ctx.get("table_name"):
        tables = [{"db_path": ctx["db_path"], "table_name": ctx["table_name"]}]
    for table in tables:
        yield {
            "query": ctx["query"],
            "username": ctx["username"],
            "display_name": ctx["display_name"],
            "db_path": table["db_path"],
            "table_name": table["table_name"],
            "is_group": ctx["is_group"],
        }


def _build_history_item(app, row, ctx, names, id_to_username, resolve_media):
    local_id, local_type, create_time, real_sender_id, content, ct, packed = row
    content = decompress_content(content, ct)
    if content is None:
        content = "(无法解压)"
    sender, text = _format_message_text(
        local_id,
        local_type,
        content,
        ctx["is_group"],
        ctx["username"],
        ctx["display_name"],
        names,
        app.display_name_fn,
        db_dir=app.db_dir,
        create_time_ts=create_time,
        resolve_media=resolve_media,
    )
    sender_label = _resolve_sender_label(
        real_sender_id,
        sender,
        ctx["is_group"],
        ctx["username"],
        ctx["display_name"],
        names,
        id_to_username,
        app.display_name_fn,
    )
    base_type = int(local_type) & 0xFFFFFFFF
    attachment = None
    if base_type == 3:
        attachment = _image_payload(app, ctx["username"], local_id, create_time, packed, content=content)
        text = "[图片]"
    return {
        "local_id": local_id,
        "timestamp": create_time,
        "time": datetime.fromtimestamp(create_time).strftime("%Y-%m-%d %H:%M"),
        "sender": sender_label,
        "text": text,
        "type": format_msg_type(local_type),
        "attachment": attachment,
    }


def _int_param(params, name, default, max_value=None):
    raw = (params.get(name) or [default])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是数字")
    if max_value is not None and value > max_value:
        value = max_value
    return value


def _str_param(params, name, default=""):
    return (params.get(name) or [default])[0].strip()


def _contact_meta_map(app):
    if hasattr(app, "web_contact_meta"):
        return app.web_contact_meta
    meta = {}
    path = app.cache.get(os.path.join("contact", "contact.db"))
    if not path:
        app.web_contact_meta = meta
        return meta
    with closing(sqlite3.connect(path)) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(contact)").fetchall()}
        wanted = [col for col in ("username", "verify_flag", "local_type", "alias", "nick_name", "remark") if col in cols]
        if not wanted:
            app.web_contact_meta = meta
            return meta
        for row in conn.execute(f"SELECT {', '.join(wanted)} FROM contact").fetchall():
            item = dict(zip(wanted, row))
            username = item.get("username")
            if username:
                meta[username] = item
    app.web_contact_meta = meta
    return meta


def _session_kind(username, meta=None):
    meta = meta or {}
    verify_flag = int(meta.get("verify_flag") or 0)
    if username == "brandsessionholder":
        return {"key": "officials", "label": "公众号入口"}
    if username == "notifymessage":
        return {"key": "service-notice", "label": "服务通知"}
    if username.startswith("@placeholder"):
        return {"key": "folded", "label": "折叠入口"}
    if username in ("filehelper", "medianote"):
        return {"key": "tool", "label": "工具"}
    if username in ("weixin", "fmessage", "qmessage", "tmessage"):
        return {"key": "system", "label": "系统"}
    if "@chatroom" in username:
        return {"key": "group", "label": "群聊"}
    if username.startswith("gh_"):
        if verify_flag == 24:
            return {"key": "service-account", "label": "服务号"}
        return {"key": "official-account", "label": "公众号"}
    if verify_flag >= 8:
        return {"key": "verified", "label": "认证账号"}
    return {"key": "contact", "label": "联系人"}


def _member_count_map(app):
    if hasattr(app, "web_member_counts"):
        return app.web_member_counts
    counts = {}
    owners = {}
    path = app.cache.get(os.path.join("contact", "contact.db"))
    if not path:
        app.web_member_counts = counts
        app.web_group_owners = owners
        return counts
    with closing(sqlite3.connect(path)) as conn:
        for username, owner, count in conn.execute(
            """
            SELECT c.username, cr.owner, COUNT(cm.member_id)
            FROM contact c
            LEFT JOIN chat_room cr ON cr.id = c.id
            LEFT JOIN chatroom_member cm ON cm.room_id = c.id
            WHERE c.username LIKE '%@chatroom'
            GROUP BY c.id, c.username, cr.owner
            """
        ).fetchall():
            counts[username] = count or 0
            owners[username] = owner or ""
    app.web_member_counts = counts
    app.web_group_owners = owners
    return counts


def _group_owner_map(app):
    _member_count_map(app)
    return getattr(app, "web_group_owners", {})


def _session_index(app):
    path = app.cache.get(os.path.join("session", "session.db"))
    if not path:
        raise RuntimeError("无法解密 session.db")

    names = get_contact_names(app.cache, app.decrypted_dir)
    meta_map = _contact_meta_map(app)
    member_counts = _member_count_map(app)
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            """
            SELECT username, unread_count, summary, last_timestamp,
                   last_msg_type, last_msg_sender, last_sender_display_name
            FROM SessionTable
            WHERE last_timestamp > 0
            """
        ).fetchall()

    results = []
    for row in rows:
        username, unread, summary, ts, msg_type, sender, sender_name = row
        is_group = "@chatroom" in username
        if isinstance(summary, bytes):
            summary = decompress_content(summary, 4) or "(压缩内容)"
        if isinstance(summary, str) and ":\n" in summary:
            summary = summary.split(":\n", 1)[1]

        sender_display = ""
        if is_group and sender:
            sender_display = names.get(sender, sender_name or sender)
        kind = _session_kind(username, meta_map.get(username, {}))

        results.append(
            {
                "conversation_id": username,
                "chat_username": username,
                "chat": names.get(username, username),
                "display_name": names.get(username, username),
                "username": username,
                "is_group": is_group,
                "kind": kind["key"],
                "kind_label": kind["label"],
                "member_count": member_counts.get(username) if is_group else None,
                "unread": unread or 0,
                "last_message": str(summary or ""),
                "last_message_preview": str(summary or ""),
                "msg_type": format_msg_type(msg_type),
                "last_message_type": format_msg_type(msg_type),
                "sender": sender_display,
                "timestamp": ts,
                "last_timestamp": ts,
                "time": datetime.fromtimestamp(ts).strftime("%m-%d %H:%M"),
                "last_time": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    return results


def _sessions(app, params):
    limit = _int_param(params, "limit", 50, max_value=500)
    cursor = _str_param(params, "cursor")
    kind_filter = _str_param(params, "kind")
    results = _session_index(app)
    if kind_filter:
        results = [item for item in results if item["kind"] == kind_filter]
    results.sort(key=lambda item: (-int(item["last_timestamp"] or 0), item["username"]))

    def key_fn(item):
        return (int(item.get("last_timestamp") or 0) * -1, item.get("username", ""))

    def cursor_fn(item):
        return _encode_cursor({"last_timestamp": item["last_timestamp"], "username": item["username"]})

    page, next_cursor = _page_after_cursor(results, limit, cursor, key_fn, cursor_fn)
    return _envelope(page, next_cursor, "last_timestamp DESC,username ASC")


def _contacts(app, params):
    query = _str_param(params, "query")
    limit = _int_param(params, "limit", 50, max_value=500)
    cursor = _str_param(params, "cursor")
    kind_filter = _str_param(params, "kind")
    contacts = get_contact_full(app.cache, app.decrypted_dir)
    meta_map = _contact_meta_map(app)
    if query:
        q = query.lower()
        contacts = [
            item
            for item in contacts
            if q in item.get("nick_name", "").lower()
            or q in item.get("remark", "").lower()
            or q in item.get("username", "").lower()
        ]
    results = []
    for item in contacts:
        kind = _session_kind(item.get("username", ""), meta_map.get(item.get("username", ""), {}))
        if kind_filter and kind["key"] != kind_filter:
            continue
        enriched = dict(item)
        enriched["kind"] = kind["key"]
        enriched["kind_label"] = kind["label"]
        enriched["display_name"] = item.get("remark") or item.get("nick_name") or item.get("username")
        enriched["is_group"] = "@chatroom" in item.get("username", "")
        results.append(enriched)
    results.sort(key=lambda item: (item.get("display_name", ""), item.get("username", "")))

    def key_fn(item):
        return (item.get("display_name", ""), item.get("username", ""))

    def cursor_fn(item):
        return _encode_cursor({"display_name": item.get("display_name", ""), "username": item.get("username", "")})

    page, next_cursor = _page_after_cursor(results, limit, cursor, key_fn, cursor_fn)
    return _envelope(page, next_cursor, "display_name,username")


def _groups(app, params):
    limit = _int_param(params, "limit", 100, max_value=1000)
    cursor = _str_param(params, "cursor")
    query = _str_param(params, "query").lower()
    min_members = _int_param(params, "min_members", 1)
    max_members_raw = _str_param(params, "max_members")
    max_members = int(max_members_raw) if max_members_raw else None
    names = get_contact_names(app.cache, app.decrypted_dir)
    member_counts = _member_count_map(app)
    owners = _group_owner_map(app)
    sessions = {item["username"]: item for item in _session_index(app) if item["is_group"]}
    items = []
    for username, member_count in member_counts.items():
        display_name = names.get(username, username)
        if query and query not in display_name.lower() and query not in username.lower():
            continue
        if member_count < min_members:
            continue
        if max_members is not None and member_count > max_members:
            continue
        session = sessions.get(username, {})
        items.append(
            {
                "conversation_id": username,
                "chat_username": username,
                "username": username,
                "display_name": display_name,
                "member_count": member_count,
                "owner": owners.get(username, ""),
                "last_timestamp": session.get("last_timestamp", 0),
                "last_time": session.get("last_time", ""),
            }
        )
    items.sort(key=lambda item: (item["member_count"], item["username"]))

    def key_fn(item):
        return (int(item.get("member_count") or 0), item.get("username", ""))

    def cursor_fn(item):
        return _encode_cursor({"member_count": item.get("member_count") or 0, "username": item.get("username", "")})

    page, next_cursor = _page_after_cursor(items, limit, cursor, key_fn, cursor_fn)
    return _envelope(page, next_cursor, "member_count,username")


def _group_members_api(app, username):
    names = get_contact_names(app.cache, app.decrypted_dir)
    member_counts = _member_count_map(app)
    owners = _group_owner_map(app)
    if username not in member_counts:
        raise LookupError(f"找不到群聊: {username}")
    result = get_group_members(username, app.cache, app.decrypted_dir)
    owner_username = owners.get(username, "")
    return {
        "group": {
            "conversation_id": username,
            "chat_username": username,
            "username": username,
            "display_name": names.get(username, username),
            "member_count": member_counts.get(username, len(result["members"])),
            "owner": owner_username,
            "owner_display_name": result.get("owner", "") or names.get(owner_username, owner_username),
        },
        "members": result["members"],
    }


def _me(app, _params):
    names = get_contact_names(app.cache, app.decrypted_dir)
    self_username = get_self_username(app.db_dir, app.cache, app.decrypted_dir)
    chats = _load_message_chat_index(app)
    timestamps = [chat["updated_at"] for chat in chats.values() if chat.get("updated_at")]
    starts = [chat["start_timestamp"] for chat in chats.values() if chat.get("start_timestamp")]
    session_count = len(_session_index(app))
    group_count = sum(1 for chat in chats.values() if chat.get("is_group"))
    return {
        "self_username": self_username or None,
        "self_display_name": names.get(self_username, self_username) if self_username else None,
        "db_dir": app.db_dir,
        "message_db_count": len([
            key for key in app.msg_db_keys
            if re.fullmatch(r"message_\d+\.db", os.path.basename(key))
        ]),
        "session_count": session_count,
        "contact_count": len(names),
        "group_count": len(_member_count_map(app)) or group_count,
        "message_count": sum(chat.get("message_count", 0) for chat in chats.values()),
        "message_time_range": {
            "start_time": datetime.fromtimestamp(min(starts)).strftime("%Y-%m-%d") if starts else None,
            "end_time": datetime.fromtimestamp(max(timestamps)).strftime("%Y-%m-%d") if timestamps else None,
        },
    }


def _load_message_chat_index(app):
    if hasattr(app, "web_message_chat_index"):
        return app.web_message_chat_index
    names = get_contact_names(app.cache, app.decrypted_dir)
    meta_map = _contact_meta_map(app)
    member_counts = _member_count_map(app)
    chats = {}
    for rel_key in app.msg_db_keys:
        db_path = app.cache.get(rel_key)
        if not db_path:
            continue
        with closing(sqlite3.connect(db_path)) as conn:
            table_to_username = {}
            try:
                for (username,) in conn.execute("SELECT user_name FROM Name2Id").fetchall():
                    if username:
                        table_to_username[f"Msg_{hashlib.md5(username.encode()).hexdigest()}"] = username
            except sqlite3.Error:
                table_to_username = {}
            for (table_name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'").fetchall():
                if not _is_safe_msg_table_name(table_name):
                    continue
                username = table_to_username.get(table_name)
                if not username:
                    continue
                count, min_ts, max_ts = conn.execute(
                    f"SELECT COUNT(*), MIN(create_time), MAX(create_time) FROM [{table_name}]"
                ).fetchone()
                if not count:
                    continue
                latest_local_id, latest_ts = conn.execute(
                    f"SELECT local_id, create_time FROM [{table_name}] ORDER BY create_time DESC, local_id DESC LIMIT 1"
                ).fetchone()
                latest_message_id = _message_id(rel_key, table_name, latest_local_id)
                chat = chats.setdefault(
                    username,
                    {
                        "conversation_id": username,
                        "chat_username": username,
                        "username": username,
                        "display_name": names.get(username, username),
                        "kind": _session_kind(username, meta_map.get(username, {}))["key"],
                        "kind_label": _session_kind(username, meta_map.get(username, {}))["label"],
                        "is_group": "@chatroom" in username,
                        "member_count": member_counts.get(username) if "@chatroom" in username else None,
                        "message_count": 0,
                        "start_timestamp": None,
                        "updated_at": 0,
                        "last_message_id": None,
                        "message_tables": [],
                    },
                )
                chat["message_count"] += count
                chat["start_timestamp"] = min_ts if chat["start_timestamp"] is None else min(chat["start_timestamp"], min_ts)
                if (latest_ts or 0, latest_message_id) >= (chat["updated_at"] or 0, chat["last_message_id"] or ""):
                    chat["updated_at"] = latest_ts or 0
                    chat["last_message_id"] = latest_message_id
                chat["message_tables"].append(
                    {
                        "rel_key": rel_key,
                        "db_path": db_path,
                        "table_name": table_name,
                        "max_create_time": max_ts or 0,
                    }
                )
    for chat in chats.values():
        chat["updated_time"] = datetime.fromtimestamp(chat["updated_at"]).strftime("%Y-%m-%d %H:%M:%S") if chat["updated_at"] else ""
        chat["start_time"] = datetime.fromtimestamp(chat["start_timestamp"]).strftime("%Y-%m-%d %H:%M:%S") if chat["start_timestamp"] else ""
    app.web_message_chat_index = chats
    return chats


def _chats(app, params):
    limit = _int_param(params, "limit", 100, max_value=1000)
    cursor = _str_param(params, "cursor")
    kind_filter = _str_param(params, "kind")
    updated_after_raw = _str_param(params, "updated_after")
    max_members_raw = _str_param(params, "max_members")
    max_members = int(max_members_raw) if max_members_raw else None
    updated_after = None
    if updated_after_raw:
        updated_after, _ = parse_time_range(updated_after_raw, "")
    items = []
    for chat in _load_message_chat_index(app).values():
        if kind_filter and chat["kind"] != kind_filter:
            continue
        if updated_after is not None and int(chat.get("updated_at") or 0) <= updated_after:
            continue
        if max_members is not None:
            member_count = chat.get("member_count")
            if member_count is None or member_count > max_members:
                continue
        item = {k: v for k, v in chat.items() if k != "message_tables"}
        items.append(item)
    items.sort(key=lambda item: (int(item.get("updated_at") or 0), item.get("conversation_id", "")))

    def key_fn(item):
        return (int(item.get("updated_at") or 0), item.get("conversation_id", ""))

    def cursor_fn(item):
        return _encode_cursor({"updated_at": item.get("updated_at") or 0, "conversation_id": item.get("conversation_id", "")})

    page, next_cursor = _page_after_cursor(items, limit, cursor, key_fn, cursor_fn)
    return _envelope(page, next_cursor, "updated_at,conversation_id")


def _chat_detail(app, username):
    chat = _load_message_chat_index(app).get(username)
    if not chat:
        raise LookupError(f"找不到聊天对象: {username}")
    item = {k: v for k, v in chat.items() if k != "message_tables"}
    item["message_time_range"] = {
        "start_time": chat.get("start_time") or None,
        "end_time": chat.get("updated_time") or None,
    }
    return item


def _message_type_key(local_type):
    try:
        value = int(local_type)
    except (TypeError, ValueError):
        return "unknown"
    base_type = value & 0xFFFFFFFF
    sub_type = value >> 32 if value > 0xFFFFFFFF else 0
    for key, expected in MSG_TYPE_FILTERS.items():
        if len(expected) == 1 and expected[0] == base_type:
            return key
        if len(expected) > 1 and expected[0] == base_type and expected[1] == sub_type:
            return key
    return "unknown"


def _message_id(rel_key, table_name, local_id):
    return f"{rel_key}:{table_name}:{local_id}"


def _query_message_rows_asc(conn, table_name, start_ts=None, end_ts=None, since_ts=None, msg_type_filter=None, limit=1000):
    if not _is_safe_msg_table_name(table_name):
        raise ValueError(f"非法消息表名: {table_name}")
    clauses = []
    params = []
    if start_ts is not None:
        clauses.append("create_time >= ?")
        params.append(start_ts)
    if end_ts is not None:
        clauses.append("create_time <= ?")
        params.append(end_ts)
    if since_ts is not None:
        clauses.append("create_time >= ?")
        params.append(since_ts)
    if msg_type_filter is not None:
        base_type = msg_type_filter[0]
        clauses.append("(local_type & 0xFFFFFFFF) = ?")
        params.append(base_type)
        if len(msg_type_filter) > 1:
            clauses.append("((local_type >> 32) & 0xFFFFFFFF) = ?")
            params.append(msg_type_filter[1])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return conn.execute(
        f"""
        SELECT local_id, local_type, create_time, real_sender_id, message_content,
               WCDB_CT_message_content, packed_info_data
        FROM [{table_name}]
        {where_sql}
        ORDER BY create_time ASC, local_id ASC
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()


def _build_api_message(app, row, ctx, names, id_to_username):
    local_id, local_type, create_time, real_sender_id, content, ct, _packed = row
    content = decompress_content(content, ct)
    if content is None:
        content = "(无法解压)"
    sender_username_from_content, text = _format_message_text(
        local_id,
        local_type,
        content,
        ctx["is_group"],
        ctx["username"],
        ctx["display_name"],
        names,
        app.display_name_fn,
        db_dir=app.db_dir,
        create_time_ts=create_time,
        resolve_media=False,
    )
    sender_username = id_to_username.get(real_sender_id, "") or sender_username_from_content
    sender_name = _resolve_sender_label(
        real_sender_id,
        sender_username_from_content,
        ctx["is_group"],
        ctx["username"],
        ctx["display_name"],
        names,
        id_to_username,
        app.display_name_fn,
    )
    self_username = get_self_username(app.db_dir, app.cache, app.decrypted_dir)
    is_from_me = sender_name == "me" or bool(self_username and sender_username == self_username)
    if not sender_username:
        sender_username = self_username if is_from_me else ctx["username"]
    if not sender_name:
        sender_name = names.get(sender_username, sender_username)
    msg_id = _message_id(ctx["rel_key"], ctx["table_name"], local_id)
    type_key = _message_type_key(local_type)
    return {
        "conversation_id": ctx["username"],
        "message_id": msg_id,
        "sort_key": {
            "timestamp": create_time,
            "message_id": msg_id,
        },
        "content_hash": _content_hash(ctx["username"], sender_username, create_time, type_key, text),
        "chat_username": ctx["username"],
        "chat_name": ctx["display_name"],
        "sender_username": sender_username,
        "sender_name": sender_name,
        "is_from_me": is_from_me,
        "timestamp": create_time,
        "time": datetime.fromtimestamp(create_time).strftime("%Y-%m-%d %H:%M:%S"),
        "type": type_key,
        "type_label": format_msg_type(local_type),
        "text": text,
        "raw_type": local_type,
    }


def _chat_messages(app, username, params):
    limit = _int_param(params, "limit", 100, max_value=1000)
    cursor = _str_param(params, "cursor")
    after_cursor = _str_param(params, "after_cursor")
    start_time = _str_param(params, "start_time")
    end_time = _str_param(params, "end_time")
    since = _str_param(params, "since")
    msg_type = _str_param(params, "type") or None
    start_ts, end_ts = parse_time_range(start_time, end_time)
    since_ts, _ = parse_time_range(since, "") if since else (None, None)
    active_cursor = after_cursor or cursor
    cursor_marker = _decode_cursor(active_cursor) if active_cursor else {}
    cursor_key = (int(cursor_marker.get("timestamp") or 0), cursor_marker.get("message_id", ""))
    type_filter = MSG_TYPE_FILTERS[msg_type] if msg_type else None

    chat = _load_message_chat_index(app).get(username)
    if not chat:
        raise LookupError(f"找不到聊天对象: {username}")
    names = get_contact_names(app.cache, app.decrypted_dir)
    collected = []
    batch_limit = max(limit * 2, 100)
    for table in chat["message_tables"]:
        ctx = {
            "query": chat["display_name"],
            "username": username,
            "display_name": chat["display_name"],
            "db_path": table["db_path"],
            "rel_key": table["rel_key"],
            "table_name": table["table_name"],
            "is_group": chat["is_group"],
        }
        with closing(sqlite3.connect(table["db_path"])) as conn:
            id_to_username = _load_name2id_maps(conn)
            rows = _query_message_rows_asc(
                conn,
                table["table_name"],
                start_ts=start_ts,
                end_ts=end_ts,
                since_ts=since_ts or (cursor_key[0] if active_cursor else None),
                msg_type_filter=type_filter,
                limit=batch_limit,
            )
            for row in rows:
                item = _build_api_message(app, row, ctx, names, id_to_username)
                item_key = (int(item["timestamp"] or 0), item["message_id"])
                if active_cursor and item_key <= cursor_key:
                    continue
                collected.append(item)
    collected.sort(key=lambda item: (int(item["timestamp"] or 0), item["message_id"]))
    page = collected[:limit]
    next_cursor = None
    if len(page) == limit:
        last = page[-1]
        next_cursor = _encode_cursor({"timestamp": last["timestamp"], "message_id": last["message_id"]})
    return _envelope(page, next_cursor, "timestamp,message_id")


def _history(app, params):
    chat = _str_param(params, "chat")
    if not chat:
        raise ValueError("缺少 chat 参数")
    limit = _int_param(params, "limit", 80, max_value=500)
    offset = _int_param(params, "offset", 0)
    start_time = _str_param(params, "start_time")
    end_time = _str_param(params, "end_time")
    msg_type = _str_param(params, "type") or None
    media = _str_param(params, "media").lower() in ("1", "true", "yes")

    validate_pagination(limit, offset, limit_max=None)
    start_ts, end_ts = parse_time_range(start_time, end_time)
    chat_ctx = resolve_chat_context(chat, app.msg_db_keys, app.cache, app.decrypted_dir)
    if not chat_ctx:
        raise LookupError(f"找不到聊天对象: {chat}")
    if not chat_ctx["db_path"]:
        raise LookupError(f"找不到 {chat_ctx['display_name']} 的消息记录")

    names = get_contact_names(app.cache, app.decrypted_dir)
    type_filter = MSG_TYPE_FILTERS[msg_type] if msg_type else None
    items, failures = _history_items(
        app,
        chat_ctx,
        names,
        start_ts=start_ts,
        end_ts=end_ts,
        limit=limit,
        offset=offset,
        msg_type_filter=type_filter,
        resolve_media=media,
    )
    lines = [
        f"[{item['time']}] {item['sender'] + ': ' if item['sender'] else ''}{item['text']}"
        for item in items
    ]
    return {
        "chat": chat_ctx["display_name"],
        "username": chat_ctx["username"],
        "is_group": chat_ctx["is_group"],
        "count": len(lines),
        "offset": offset,
        "limit": limit,
        "messages": lines,
        "items": items,
        "failures": failures,
    }


def _search(app, params):
    keyword = _str_param(params, "keyword") or _str_param(params, "q")
    if not keyword:
        raise ValueError("缺少 q 或 keyword 参数")
    chat = _str_param(params, "chat")
    limit = _int_param(params, "limit", 50, max_value=500)
    offset = _int_param(params, "offset", 0)
    start_time = _str_param(params, "start_time")
    end_time = _str_param(params, "end_time")
    msg_type = _str_param(params, "type") or None

    validate_pagination(limit, offset)
    start_ts, end_ts = parse_time_range(start_time, end_time)
    names = get_contact_names(app.cache, app.decrypted_dir)
    candidate_limit = _candidate_page_size(limit, offset)
    type_filter = MSG_TYPE_FILTERS[msg_type] if msg_type else None

    if chat:
        chat_ctx = resolve_chat_context(chat, app.msg_db_keys, app.cache, app.decrypted_dir)
        if not chat_ctx:
            raise LookupError(f"找不到聊天对象: {chat}")
        if not chat_ctx["db_path"]:
            raise LookupError(f"找不到 {chat_ctx['display_name']} 的消息记录")
        entries, failures = collect_chat_search(
            chat_ctx,
            names,
            keyword,
            app.display_name_fn,
            start_ts=start_ts,
            end_ts=end_ts,
            candidate_limit=candidate_limit,
            msg_type_filter=type_filter,
        )
        scope = chat_ctx["display_name"]
    else:
        entries, failures = search_all_messages(
            app.msg_db_keys,
            app.cache,
            names,
            keyword,
            app.display_name_fn,
            start_ts=start_ts,
            end_ts=end_ts,
            candidate_limit=candidate_limit,
            msg_type_filter=type_filter,
        )
        scope = "全部消息"

    paged = _page_ranked_entries(entries, limit, offset)
    return {
        "scope": scope,
        "keyword": keyword,
        "count": len(paged),
        "offset": offset,
        "limit": limit,
        "results": [item[1] for item in paged],
        "failures": failures,
    }


class WebHandler(SimpleHTTPRequestHandler):
    server_version = "WeChatCLIWeb/0.1"

    def __init__(self, *args, app_context=None, **kwargs):
        self.app_context = app_context
        super().__init__(*args, directory=str(WEB_ROOT), **kwargs)

    def log_message(self, fmt, *args):
        click.echo(f"[web] {self.address_string()} - {fmt % args}")

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        token = getattr(self.app_context, "web_api_token", "")
        if token:
            self.send_header("Set-Cookie", f"wechat_cli_api_token={token}; Path=/; SameSite=Strict")
        super().end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            if parsed.path != "/api/health" and not self._authorized():
                self._json(
                    {"error": {"code": "unauthorized", "message": "Missing or invalid API token"}},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return
            self._handle_api(parsed.path, parse_qs(parsed.query))
            return
        if parsed.path == "/":
            self.path = "/index.html"
        super().do_GET()

    def _authorized(self):
        token = getattr(self.app_context, "web_api_token", "")
        if not token:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), token):
            return True
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "wechat_cli_api_token" and secrets.compare_digest(value, token):
                return True
        return False

    def _handle_api(self, path, params):
        if path.startswith("/api/media/"):
            self._handle_media(path.rsplit("/", 1)[-1])
            return
        if path == "/api/health":
            self._json({"ok": True, "service": "wechat-cli-data-api", "version": "1.0-draft"})
            return
        group_members_match = re.fullmatch(r"/api/groups/([^/]+)/members", path)
        if group_members_match:
            try:
                data = _group_members_api(self.app_context, unquote(group_members_match.group(1)))
                self._json(data)
            except (LookupError, ValueError) as exc:
                self._json({"error": {"code": "bad_request", "message": str(exc)}}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._json({"error": {"code": "internal_error", "message": str(exc)}}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        chat_messages_match = re.fullmatch(r"/api/chats/([^/]+)/messages", path)
        if chat_messages_match:
            try:
                data = _chat_messages(self.app_context, unquote(chat_messages_match.group(1)), params)
                self._json(data)
            except (LookupError, ValueError) as exc:
                self._json({"error": {"code": "bad_request", "message": str(exc)}}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._json({"error": {"code": "internal_error", "message": str(exc)}}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        chat_detail_match = re.fullmatch(r"/api/chats/([^/]+)", path)
        if chat_detail_match:
            try:
                data = _chat_detail(self.app_context, unquote(chat_detail_match.group(1)))
                self._json(data)
            except (LookupError, ValueError) as exc:
                self._json({"error": {"code": "bad_request", "message": str(exc)}}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._json({"error": {"code": "internal_error", "message": str(exc)}}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        routes = {
            "/api/me": _me,
            "/api/sessions": _sessions,
            "/api/contacts": _contacts,
            "/api/chats": _chats,
            "/api/groups": _groups,
            "/api/history": _history,
            "/api/search": _search,
        }
        handler = routes.get(path)
        if not handler:
            self._json({"error": {"code": "not_found", "message": "Endpoint not found"}}, status=HTTPStatus.NOT_FOUND)
            return
        direct_response = path in {"/api/me", "/api/sessions", "/api/contacts", "/api/chats", "/api/groups"}
        try:
            data = handler(self.app_context, params)
            self._json(data if direct_response else {"ok": True, "data": data})
        except (LookupError, ValueError) as exc:
            error = {"error": {"code": "bad_request", "message": str(exc)}} if direct_response else {"ok": False, "error": str(exc)}
            self._json(error, status=HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            error = {"error": {"code": "internal_error", "message": str(exc)}} if direct_response else {"ok": False, "error": str(exc)}
            self._json(error, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_media(self, token):
        path = getattr(self.app_context, "web_media", {}).get(token)
        if not path:
            path = _resolve_cached_media(self.app_context, token)
        if not path or not _is_safe_media_path(self.app_context, path):
            self._json({"ok": False, "error": "media_not_found"}, status=HTTPStatus.NOT_FOUND)
            return
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError as exc:
            self._json({"ok": False, "error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", _mime_for_path(path))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", f'inline; filename="{os.path.basename(path)}"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status=HTTPStatus.OK):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@click.command("web")
@click.option("--host", default="127.0.0.1", show_default=True, help="监听地址")
@click.option("--port", default=8765, show_default=True, help="监听端口")
@click.option("--no-open", is_flag=True, help="不自动打开浏览器")
@click.option("--config", "config_path", default=None, help="config.json 路径（默认自动查找）")
@click.option("--api-token", default=None, envvar="WECHAT_CLI_API_TOKEN", help="API Bearer token（默认启动时随机生成）")
@click.option("--no-token", is_flag=True, help="禁用 API token 校验（仅建议临时本机调试）")
def web(host, port, no_open, config_path, api_token, no_token):
    """启动本地 Web UI。"""
    app_context = AppContext(config_path)
    app_context.web_api_token = "" if no_token else (api_token or secrets.token_urlsafe(32))

    def factory(*args, **kwargs):
        return WebHandler(*args, app_context=app_context, **kwargs)

    server = ThreadingHTTPServer((host, port), factory)
    url = f"http://{host}:{port}/"
    click.echo(f"WeChat CLI Web UI: {url}")
    click.echo("仅建议监听 127.0.0.1；按 Ctrl+C 停止。")
    if app_context.web_api_token:
        click.echo(f"API token: {app_context.web_api_token}")
        click.echo("外部项目请求 API 时使用: Authorization: Bearer <API token>")
    else:
        click.echo("[!] API token 校验已禁用。")
    if not no_open:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        click.echo("\n正在停止 Web UI...")
    finally:
        server.server_close()
