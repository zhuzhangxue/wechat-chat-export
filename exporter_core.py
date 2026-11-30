# -*- coding: utf-8 -*-
from __future__ import annotations

import gc
import hashlib
import html
import io
import json
import os
import re
import shutil
import tempfile
import subprocess
import sys
import tarfile
import threading
import time
import unicodedata
import urllib.request
import zipfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
import xml.etree.ElementTree as ET

import zstandard as zstd
from wechatauto import MediaDownloader, WeChatDB
from PIL import Image, ImageStat

from time_ranges import (
    describe_ranges,
    filter_rows_by_ranges,
    parse_time_ranges,
)

APP_VERSION = "1.4.0"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

RUST_SILK_URL = (
    "https://github.com/Wangnov/rust-silk/releases/download/v0.1.3/"
    "rust-silk-x86_64-pc-windows-msvc.zip"
)
RUST_SILK_ZIP_SHA256 = (
    "44a01bc0f3ec3ec6f6044b656869b0dd7c298329d12f07c7f7a846be72a89504"
)

TYPE_LABEL = {
    1: "文本",
    3: "图片",
    34: "语音",
    43: "视频",
    62: "视频",
    47: "动画表情",
    48: "位置",
    49: "文件/链接/卡片",
    10000: "系统消息",
}


# 微信数据目录下常见的一层容器目录名；账号目录就在它们里面。
WECHAT_DATA_SUBDIRS = ("xwechat_files", "WeChat Files", "xwechat_files_data")

SENSITIVE_TEMP_ROOT_NAME = "wechat-chat-export-sensitive"
LEGACY_WECHATAUTO_CACHE_NAME = "wechatauto_db"
SENSITIVE_OWNER_MARKER = ".owner.json"
UNMARKED_STALE_SECONDS = 24 * 60 * 60
UPSTREAM_KEYS_ENV = "WECHATAUTO_KEYS_DIR"
_SENSITIVE_SANDBOX_LOCK = threading.RLock()


class AmbiguousContactError(ValueError):
    """A keyword matches several conversations and cannot be resolved safely."""

    def __init__(self, message, candidates):
        super().__init__(message)
        self.candidates = candidates


class EmptyConversationError(ValueError):
    """A resolved conversation exists, but no local message rows were found."""


def sensitive_cache_locations() -> dict[str, str]:
    # 返回本项目可能涉及的敏感临时缓存目录。
    temp_root = Path(tempfile.gettempdir())
    return {
        "current": str(temp_root / SENSITIVE_TEMP_ROOT_NAME),
        "legacy": str(temp_root / LEGACY_WECHATAUTO_CACHE_NAME),
    }


def _write_owner_marker(workdir: Path) -> bool:
    # 记录创建该目录的进程，供下次启动判断“是否仍有实例正在使用”。
    marker = Path(workdir) / SENSITIVE_OWNER_MARKER
    try:
        marker.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        return False
    return True


def _create_sensitive_workdir() -> Path:
    # 只负责创建本次独立工作目录；失效残留由 export_chat() 在导出前统一清理。
    root = Path(sensitive_cache_locations()["current"])
    root.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="run-", dir=root))
    # 标记失败不应阻止导出；这种目录以后按“无标记目录”保守处理。
    _write_owner_marker(workdir)
    return workdir



def _suspend_upstream_file_logger():
    """Temporarily stop wechatauto from writing ./wechatauto_logs."""
    state = {
        "param": None,
        "enabled": None,
        "handler": None,
        "handler_attached": False,
    }
    try:
        import logging
        from wechatauto.param import WxParam

        state["param"] = WxParam
        state["enabled"] = getattr(WxParam, "ENABLE_FILE_LOGGER", None)
        if hasattr(WxParam, "ENABLE_FILE_LOGGER"):
            WxParam.ENABLE_FILE_LOGGER = False

        try:
            from wechatauto.logger import wxlog
            handler = getattr(wxlog, "file_handler", None)
            root = logging.getLogger()
            if handler is not None and handler in root.handlers:
                root.removeHandler(handler)
                state["handler"] = handler
                state["handler_attached"] = True
        except Exception:
            pass
    except Exception:
        pass
    return state


def _restore_upstream_file_logger(state):
    if not state:
        return
    try:
        param = state.get("param")
        if param is not None and state.get("enabled") is not None:
            param.ENABLE_FILE_LOGGER = state["enabled"]
    except Exception:
        pass
    if state.get("handler") is not None and state.get("handler_attached"):
        try:
            import logging
            root = logging.getLogger()
            if state["handler"] not in root.handlers:
                root.addHandler(state["handler"])
        except Exception:
            pass



def _find_weixin_pids_compat(_db):
    '''Locale-safe PID lookup for wechatauto-replica 1.2.4.4.

    Upstream 1.2.4.4 lets subprocess choose the text encoding for tasklist.
    Under UTF-8 mode on Chinese Windows that can fail in the reader thread
    and leave stdout as None. Later upstream versions fixed this by decoding
    tasklist explicitly as GBK. Keep the same narrow workaround scoped to
    the export sandbox.
    '''
    try:
        result = subprocess.run(
            [
                "tasklist",
                "/FI",
                "IMAGENAME eq Weixin.exe",
                "/FO",
                "CSV",
                "/NH",
            ],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return []

    pids = []
    for line in (result.stdout or "").strip().splitlines():
        parts = line.strip('"').split('","')
        if len(parts) >= 2 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


@contextmanager
def _upstream_sensitive_sandbox(workdir: Path):
    # Keep wechatauto 1.2.4.4 key caches inside the current run-* directory.
    workdir = Path(workdir)
    stable_keys = workdir / "upstream-stable-keys"
    upstream_temp = workdir / "upstream-temp"
    stable_keys.mkdir(parents=True, exist_ok=True)
    upstream_temp.mkdir(parents=True, exist_ok=True)

    # tempfile.tempdir is process-global. Serialize the whole export sandbox,
    # then restore both settings in finally.
    with _SENSITIVE_SANDBOX_LOCK:
        had_env = UPSTREAM_KEYS_ENV in os.environ
        old_env = os.environ.get(UPSTREAM_KEYS_ENV)
        old_tempdir = tempfile.tempdir
        upstream_logger_state = _suspend_upstream_file_logger()

        # Scoped compatibility fix for wechatauto-replica 1.2.4.4:
        # its tasklist subprocess can decode with UTF-8 on Chinese Windows.
        old_pid_finder = getattr(WeChatDB, "_find_weixin_pids", None)
        pid_finder_patched = False
        if callable(old_pid_finder):
            try:
                WeChatDB._find_weixin_pids = _find_weixin_pids_compat
                pid_finder_patched = True
            except Exception:
                pass

        os.environ[UPSTREAM_KEYS_ENV] = str(stable_keys)
        tempfile.tempdir = str(upstream_temp)
        try:
            yield
        finally:
            tempfile.tempdir = old_tempdir
            if pid_finder_patched:
                try:
                    WeChatDB._find_weixin_pids = old_pid_finder
                except Exception:
                    pass
            if had_env:
                os.environ[UPSTREAM_KEYS_ENV] = old_env or ""
            else:
                os.environ.pop(UPSTREAM_KEYS_ENV, None)
            _restore_upstream_file_logger(upstream_logger_state)


def _pid_is_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False

    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        # psutil 异常时宁可把目录当作仍在使用，避免误删活动导出。
        return True


def clear_current_sensitive_cache():
    # 自动清理本项目自己的“确定已失效”敏感工作目录。
    # 带 owner 标记且 PID 已不存在：立即删除；PID 仍存在：跳过。
    # 旧测试版的无标记目录：只在超过 24 小时后删除。
    # 永远不自动删除旧版共享目录 %TEMP%\wechatauto_db。
    root = Path(sensitive_cache_locations()["current"])
    report = {"removed": [], "missing": [], "failed": [], "skipped": []}

    if not root.exists():
        report["missing"].append(str(root))
        return report

    try:
        children = list(root.iterdir())
    except OSError as exc:
        report["failed"].append({
            "path": str(root),
            "error": f"{type(exc).__name__}: {exc}",
        })
        return report

    now = datetime.now().timestamp()
    for child in children:
        if not child.is_dir() or not child.name.startswith("run-"):
            report["skipped"].append(str(child))
            continue

        marker = child / SENSITIVE_OWNER_MARKER
        owner_pid = None
        marker_valid = False
        if marker.is_file():
            try:
                payload = json.loads(marker.read_text(encoding="utf-8-sig"))
                owner_pid = payload.get("pid")
                marker_valid = owner_pid is not None
            except (OSError, ValueError, json.JSONDecodeError):
                marker_valid = False

        if marker_valid:
            if _pid_is_alive(owner_pid):
                report["skipped"].append(str(child))
                continue
        else:
            # 兼容此前已经产生的无 owner 标记目录：
            # 最近 24 小时内一律保留，避免误删另一个旧实例正在使用的目录。
            try:
                age = max(0.0, now - child.stat().st_mtime)
            except OSError:
                report["skipped"].append(str(child))
                continue
            if age < UNMARKED_STALE_SECONDS:
                report["skipped"].append(str(child))
                continue

        try:
            shutil.rmtree(child)
        except OSError as exc:
            report["failed"].append({
                "path": str(child),
                "error": f"{type(exc).__name__}: {exc}",
            })
        else:
            report["removed"].append(str(child))

    try:
        root.rmdir()
    except OSError:
        pass

    return report


CLEANUP_RETRY_DELAY_SECONDS = 0.5


def _remove_tree(workdir: Path):
    try:
        shutil.rmtree(workdir)
    except FileNotFoundError:
        return True, None
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, None


def _cleanup_sensitive_workdir(workdir: Path, progress=None):
    # 尽力删除一次性工作目录，不用清理错误覆盖原始导出结果。
    workdir = Path(workdir)

    # 在 CPython 3.13.13 上实测：sqlite3.Connection 通过 lru_cache 语句缓存引用自身，
    # 未显式 close() 的连接处在循环引用中，只有循环 GC 才会真正关闭文件句柄。
    # 上游 WeChatDB.get_self_info()（wechatauto-replica 1.2.4.4）打开 contact.db
    # 后没有关闭；在 Windows 上，这个仍打开的解密库会让 rmtree 失败，
    # 导致解密数据库和 keys.json 残留。删除前先回收，失败再回收并重试一次。
    gc.collect()
    ok, error = _remove_tree(workdir)
    if not ok:
        gc.collect()
        time.sleep(CLEANUP_RETRY_DELAY_SECONDS)
        ok, error = _remove_tree(workdir)
    if not ok and workdir.exists():
        # rmtree 可能已删掉 owner 标记；补写回去，使本进程退出后
        # 下一次启动 / 导出能立即自动清理，而不是按“无标记目录”等待 24 小时。
        _write_owner_marker(workdir)

    if ok:
        if progress:
            progress("敏感临时缓存已清理。")
        try:
            workdir.parent.rmdir()
        except OSError:
            pass
    elif progress:
        progress(
            "敏感临时缓存清理失败："
            f"{workdir}（{error}）。"
            "请在没有导出任务运行时使用“清除敏感缓存”重试。"
        )
    return ok, error


def clear_sensitive_cache():
    # 显式清理当前版本临时目录和旧版 wechatauto 默认缓存。
    # 旧版目录也可能被其他直接使用 wechatauto-replica 的程序共用，
    # 因此只在用户主动触发本函数时删除。
    locations = sensitive_cache_locations()
    report = {"removed": [], "missing": [], "failed": []}

    for key in ("current", "legacy"):
        path = Path(locations[key])
        if not path.exists():
            report["missing"].append(str(path))
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            report["failed"].append({
                "path": str(path),
                "error": f"{type(exc).__name__}: {exc}",
            })
        else:
            report["removed"].append(str(path))

    return report


def resolve_db_dir(path) -> str:
    """把用户给出的微信数据目录规整成 WeChatDB 需要的 db_dir。

    WeChatDB 的 db_dir 指的是「账号目录的父目录」，即满足
    ``<db_dir>/<账号>/db_storage`` 的那一层。但用户通常只知道自己在微信
    「设置 → 文件管理」里看到的那个目录，例如 ``D:/WeChatData``，
    真实布局却是 ``D:/WeChatData/xwechat_files/<账号>/db_storage``。

    上游只在自动探测路径时做这层兼容，显式传 db_dir 时不做，这里补上，
    让两种写法都能用。
    """
    base = Path(path).expanduser()
    if not base.is_dir():
        raise ValueError(f"微信数据目录不存在：{base}")

    last_error = None
    for cand in [base] + [base / name for name in WECHAT_DATA_SUBDIRS]:
        if not cand.is_dir():
            continue
        try:
            if any((child / "db_storage").is_dir() for child in cand.iterdir()):
                return str(cand)
        except OSError as exc:
            # 记下来，等所有候选都试完再决定报哪个错：目录读不动和目录里
            # 确实没有账号数据是两回事，混成一句会让排障走弯路。
            last_error = exc
            continue

    if last_error is not None:
        raise ValueError(
            f"读取 {base} 时出错：{last_error}。"
            "请确认对该目录有读取权限，且目录没有被占用或断开连接。"
        ) from last_error

    raise ValueError(
        f"在 {base} 下没有找到微信账号数据（<账号>/db_storage）。"
        "请指向微信「设置 → 文件管理」里显示的数据目录。"
    )


def safe_folder_name(name: str) -> str:
    name = (name or "未命名会话").strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")
    if not name:
        name = "未命名会话"
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if name.upper() in reserved:
        name = "_" + name
    return name[:100]


def safe_file_name(name: str, fallback="file") -> str:
    name = Path(name or fallback).name.strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")
    if not name:
        name = fallback
    stem = Path(name).stem[:120] or fallback
    suffix = Path(name).suffix[:20]
    result = stem + suffix
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if Path(result).stem.upper() in reserved:
        result = "_" + result
    return result


def low_type(t):
    if isinstance(t, int) and t > 0xFFFF:
        return t & 0xFF
    return t


def decompress_zstd(data: bytes) -> bytes:
    with zstd.ZstdDecompressor().stream_reader(io.BytesIO(data)) as reader:
        return reader.read()


def decode_blob(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.replace("\x00", "").strip()
    if not isinstance(value, (bytes, bytearray)):
        return str(value).strip()

    data = bytes(value)
    if data.startswith(ZSTD_MAGIC):
        try:
            data = decompress_zstd(data)
        except Exception:
            return ""

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="ignore")

    text = text.replace("\x00", "").strip()
    positions = [
        p for p in (text.find("<msg"), text.find("<appmsg"), text.find("<sysmsg"))
        if p >= 0
    ]
    if positions:
        text = text[min(positions):]
    return text.strip()


def clean_text(s: str) -> str:
    s = html.unescape(s or "")
    return s.replace("\r\n", "\n").replace("\r", "\n").strip()


def xml_root(text: str):
    if not text or "<" not in text:
        return None
    candidate = text.strip()
    starts = [
        p for p in (
            candidate.find("<msg"),
            candidate.find("<appmsg"),
            candidate.find("<sysmsg"),
        )
        if p >= 0
    ]
    if starts:
        candidate = candidate[min(starts):]

    endings = []
    for closing in ("</msg>", "</appmsg>", "</sysmsg>"):
        idx = candidate.rfind(closing)
        if idx >= 0:
            endings.append(idx + len(closing))
    if endings:
        candidate = candidate[:max(endings)]

    try:
        return ET.fromstring(candidate)
    except Exception:
        return None


def parse_app_message(text: str) -> str:
    root = xml_root(text)
    if root is None:
        plain = re.sub(r"<[^>]+>", " ", text or "")
        plain = re.sub(r"\s+", " ", html.unescape(plain)).strip()
        return plain if plain else "[文件/链接/卡片]"

    appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    if appmsg is None:
        appmsg = root.find(".//appmsg")
    if appmsg is None:
        return "[文件/链接/卡片]"

    app_type = clean_text(appmsg.findtext("type") or "")
    title = clean_text(appmsg.findtext("title") or "")
    desc = clean_text(appmsg.findtext("des") or "")
    url = clean_text(appmsg.findtext("url") or "")

    # 引用回复
    if app_type == "57":
        refer = appmsg.find("refermsg")
        if refer is None:
            refer = appmsg.find(".//refermsg")
        ref_name = (
            clean_text(refer.findtext("displayname") or "")
            if refer is not None else ""
        )
        ref_content = (
            clean_text(refer.findtext("content") or "")
            if refer is not None else ""
        )
        ref_type = (
            clean_text(refer.findtext("type") or "")
            if refer is not None else ""
        )

        if not ref_content:
            ref_content = "[原引用内容未解析]"
        elif ref_type and ref_type != "1" and ref_content.startswith("<"):
            ref_content = f"[被引用消息 type={ref_type}]"

        reply = title or desc or "[引用回复]"
        return f"{reply}\n    ↳ 引用 {ref_name or '对方'}：{ref_content}"

    # 视频号分享通常是 local_type 49 + appmsg type 51。
    # 不能让上面的“请升级微信”占位 URL 把它误判成普通链接。
    if app_type == "51":
        finder = _parse_finder_feed(text)
        if finder:
            author = finder.get("nickname") or finder.get("username") or ""
            finder_desc = finder.get("desc") or ""
            if author and finder_desc:
                return f"[视频号] {author}：{finder_desc}"
            if finder_desc:
                return f"[视频号] {finder_desc}"
            if author:
                return f"[视频号] {author}"
        return "[视频号分享]"

    if app_type == "6":
        return f"[文件] {title}".strip()

    if url:
        if title and desc:
            return f"[链接] {title}｜{desc}"
        if title:
            return f"[链接] {title}"
        return "[链接]"

    if title and desc:
        return f"[卡片] {title}｜{desc}"
    if title:
        return f"[卡片] {title}"
    if desc:
        return f"[卡片] {desc}"
    return "[文件/链接/卡片]"

def parse_system_message(text: str) -> str:
    text = clean_text(text)
    if not text:
        return "[系统消息]"

    if "<sysmsg" in text and "revokemsg" in text:
        root = xml_root(text)
        if root is not None:
            content = clean_text(root.findtext(".//revokemsg/content") or "")
            if content:
                return f"[撤回] {content}"
        m = re.search(r"<content>(.*?)</content>", text, re.S)
        if m:
            content = clean_text(
                re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1))
            )
            if content:
                return f"[撤回] {content}"
        return "[撤回了一条消息]"

    if "<sysmsg" in text:
        root = xml_root(text)
        if root is not None:
            for xpath in (".//content", ".//title", ".//tips"):
                value = clean_text(root.findtext(xpath) or "")
                if value:
                    return f"[系统] {value}"
        plain = re.sub(r"<[^>]+>", " ", text)
        plain = re.sub(r"\s+", " ", html.unescape(plain)).strip()
        return f"[系统] {plain}" if plain else "[系统消息]"

    return f"[系统] {text}"


GROUP_PREFIX_RE = re.compile(r"^(wxid_[0-9A-Za-z_-]+|[^:\r\n]+@chatroom):\s*")


def strip_group_prefix(text: str):
    """群文本常见形态：wxid_xxx: 正文。返回 (发送者wxid, 去前缀正文)。"""
    if not text:
        return "", text
    m = GROUP_PREFIX_RE.match(text)
    if not m:
        return "", text
    return m.group(1), text[m.end():]


def parse_content(
    raw_type,
    message_content,
    compress_content=None,
    group_prefix_strip=False,
) -> str:
    t = low_type(raw_type)
    text = decode_blob(message_content)
    if not text and compress_content not in (None, b"", ""):
        text = decode_blob(compress_content)

    if group_prefix_strip:
        _, text = strip_group_prefix(text)

    if t == 1:
        if text:
            if "<appmsg" in text or text.lstrip().startswith("<msg"):
                parsed = parse_app_message(text)
                if parsed and parsed != "[文件/链接/卡片]":
                    return parsed
            return clean_text(text)
        return "[文本]"
    if t == 49:
        return parse_app_message(text)
    if t == 3:
        return "[图片]"
    if t == 34:
        return "[语音]"
    if t in {43, 62}:
        return "[视频]"
    if t == 47:
        return "[动画表情]"
    if t == 48:
        return "[位置]"
    if t == 10000:
        return parse_system_message(text)
    return clean_text(text) if text else f"[消息 type={raw_type}]"

def _contact_label(item) -> str:
    remark = item.get("remark") or ""
    nick = item.get("nick_name") or ""
    username = item.get("username") or ""
    if remark and nick and remark != nick:
        shown = f"{remark}（昵称：{nick}）"
    else:
        shown = remark or nick or username
    return f"{shown} [{username}]"


def _has_local_chat(db, username, chat_hashes=None) -> bool:
    if chat_hashes is None:
        chat_hashes = _batch_message_hashes(db)
    digest = hashlib.md5(username.encode("utf-8")).hexdigest().casefold()
    return digest in chat_hashes


def find_contact(db: WeChatDB, keyword: str, chat_hashes=None):
    """按备注 / 昵称 / 微信号解析唯一会话；无法唯一确定时报错而不是猜测。

    上游 search_contact 是对昵称、备注、username、alias 的模糊匹配，并且
    contact.db 里还包含大量非好友群成员，同名非常常见。规则：

    1. 输入与某个 username 完全相同 → 直接使用；
    2. 否则按“备注完全相同” → “昵称完全相同” → “模糊匹配”逐级查找，
       在第一个有结果的层级内决定；
    3. 同一层级有多个候选时，只保留本机确实有聊天记录的会话
       （没有聊天记录的对象本来就无法导出，排除它们不是猜测）；
    4. 仍有多个 → AmbiguousContactError 并列出候选；一个都没有 → ValueError。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        raise ValueError("请输入好友备注名、昵称或群名。")

    seen = set()
    results = []
    for item in db.search_contact(keyword) or []:
        username = _identity_username(item.get("username"))
        if username is None or username in seen:
            continue
        seen.add(username)
        results.append({**item, "username": username})
    if not results:
        raise ValueError(f"没有找到联系人或群聊：{keyword}")

    by_username = [x for x in results if x["username"] == keyword]
    if by_username:
        return by_username[0]

    tiers = (
        ("备注完全相同", [x for x in results if (x.get("remark") or "") == keyword]),
        ("昵称完全相同", [x for x in results if (x.get("nick_name") or "") == keyword]),
        ("模糊匹配", results),
    )
    tier_name, candidates = next((name, items) for name, items in tiers if items)
    if len(candidates) == 1:
        return candidates[0]

    hashes = chat_hashes if chat_hashes is not None else _batch_message_hashes(db)
    with_chats = [x for x in candidates if _has_local_chat(db, x["username"], hashes)]
    if len(with_chats) == 1:
        return with_chats[0]
    if not with_chats:
        raise ValueError(
            f"“{keyword}”{tier_name}的 {len(candidates)} 个对象在本机都没有聊天记录："
            + "、".join(_contact_label(x) for x in candidates[:5])
            + ("……" if len(candidates) > 5 else "")
        )

    shown = with_chats[:10]
    lines = "\n".join(f"  - {_contact_label(x)}" for x in shown)
    more = f"\n  ……另有 {len(with_chats) - len(shown)} 个" if len(with_chats) > len(shown) else ""
    raise AmbiguousContactError(
        f"“{keyword}”{tier_name}的有 {len(with_chats)} 个有聊天记录的会话，无法确定是哪一个，"
        f"为避免导出错人已停止：\n{lines}{more}\n"
        "请输入更完整的备注名，或改用方括号里的 username，"
        "或使用“多选导出”从列表中勾选。",
        with_chats,
    )


def table_columns(conn, table: str) -> set[str]:
    return {
        r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _sender_id(value) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        value = value.lstrip("0") or "0"
        if len(value) > 19:
            return None
        value = int(value)
    if type(value) is int and 0 < value <= 0x7FFFFFFFFFFFFFFF:
        return value
    return None


def _sender_map(conn) -> tuple[dict, str]:
    cols = {name.lower() for name in table_columns(conn, "Name2Id")}
    if not cols:
        return {}, "missing_name2id"
    if "user_name" not in cols:
        return {}, "unsupported_name2id"
    # real_sender_id is a rowid in this shard, not in message_resource.db.
    # Query errors must propagate rather than turning into guessed identities.
    return dict(conn.execute("SELECT rowid, user_name FROM Name2Id")), "resolved"


def _identity_username(value) -> str | None:
    if isinstance(value, str) and value and not any(c.isspace() or c == "\x00" for c in value):
        return value
    return None


def _json_message_id(value):
    # Malformed SQLite BLOB IDs still need lossless, JSON-safe diagnostics.
    if isinstance(value, bytes):
        return {"encoding": "hex", "value": value.hex()}
    return value


def load_rows(db: WeChatDB, username: str):
    """跨全部 message_*.db 读取，保留来源库，避免只命中第一个分片。"""
    md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
    table = "Msg_" + md5hex
    rows = []

    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                continue

            cols = table_columns(conn, table)
            wanted = [
                "local_id", "local_type", "server_id", "real_sender_id",
                "create_time", "message_content", "source", "compress_content",
                "packed_info_data", "sort_seq",
            ]
            select_cols = [c for c in wanted if c in cols]
            sender_index, map_status = _sender_map(conn)
            cur = conn.execute(
                "SELECT " + ", ".join(select_cols) + f" FROM {table}"
            )
            names = [d[0] for d in cur.description]
            for raw in cur.fetchall():
                item = dict(zip(names, raw))
                for c in wanted:
                    item.setdefault(c, None)
                item["_db_rel"] = rel
                sid = _sender_id(item["real_sender_id"])
                sender_username = _identity_username(sender_index.get(sid))
                if sid is None:
                    sender_status = "invalid_sender_id"
                elif map_status != "resolved":
                    sender_status = map_status
                elif sid not in sender_index:
                    sender_status = "unmapped_sender_id"
                elif sender_username is None:
                    sender_status = "invalid_sender_username"
                else:
                    sender_status = "resolved"
                item["_sender_username"] = sender_username
                item["_sender_status"] = sender_status
                rows.append(item)
        finally:
            conn.close()

    rows.sort(
        key=lambda r: (
            (r.get("sort_seq") or 0),
            (r.get("local_id") or 0),
        )
    )
    return rows


def fmt_time(ts) -> str:
    try:
        value = int(ts)
        if value > 10_000_000_000:
            value //= 1000
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts or "")


def resolve_sender(
    row,
    is_group,
    target_username,
    target_name,
    nicks,
    self_username,
):
    username = row.get("_sender_username")
    status = row.get("_sender_status", "unmapped_sender_id")
    is_self = None
    used_group_prefix = False

    if low_type(row.get("local_type")) == 10000:
        sender = "系统消息"
        status = "system"
    elif username is None:
        sender = "未知发送者"
    else:
        is_self = username == self_username if self_username else None
        if is_self:
            sender = "我"
        elif not is_group and username != target_username:
            sender = "未知发送者（私聊身份异常）" if self_username else "未知发送者（本机账号未确认）"
            status = "unexpected_private_sender" if self_username else "self_unknown"
        else:
            sender = (nicks.get(username) or username) if is_group else target_name
        if self_username is None:
            status = "self_unknown"
        if sender == "我" and is_self is not True:
            sender = f"我（{username}）"

    if is_group and username and status != "system":
        raw_text = decode_blob(row.get("message_content")) or decode_blob(row.get("compress_content"))
        prefix_wxid, _ = strip_group_prefix(raw_text)
        # A wxid-looking sentence is not evidence of authorship.
        used_group_prefix = prefix_wxid == username and not username.endswith("@chatroom")

    return {
        "sender": sender,
        "sender_username": username,
        "is_self": is_self,
        "sender_status": status,
    }, used_group_prefix



def _extract_media_md5(row: dict) -> str:
    """旧式兜底：从消息自身字段里找 32 位十六进制串。

    注意：微信 4.x 图片文件名使用的 fileHash 不一定等于消息 XML 里的 md5，
    所以图片定位会优先查询 message_resource.db，这里只做 fallback。
    """
    for value in (row.get("packed_info_data"), row.get("message_content")):
        if isinstance(value, (bytes, bytearray)):
            m = re.search(rb"([0-9a-fA-F]{32})", bytes(value))
            if m:
                return m.group(1).decode("ascii").lower()
        elif isinstance(value, str):
            m = re.search(r"([0-9a-fA-F]{32})", value)
            if m:
                return m.group(1).lower()
    return ""


def _find_db_rel(db: WeChatDB, basename: str):
    target = basename.casefold()
    for item in getattr(db, "_db_files", []):
        if len(item) < 2:
            continue
        rel, path = item[0], item[1]
        if Path(path).name.casefold() == target:
            return rel
    return None


def _extract_resource_hash(blob) -> str:
    """从 MessageResourceInfo.packed_info 的 protobuf blob 中提取图片 fileHash。"""
    if blob is None:
        return ""
    if isinstance(blob, str):
        data = blob.encode("utf-8", "ignore")
    elif isinstance(blob, (bytes, bytearray, memoryview)):
        data = bytes(blob)
    else:
        return ""

    # 常见 protobuf: 12 22 0a 20 + 32 ASCII hex
    marker = b"\x12\x22\x0a\x20"
    pos = data.find(marker)
    if pos >= 0 and pos + 4 + 32 <= len(data):
        cand = data[pos + 4: pos + 4 + 32]
        if re.fullmatch(rb"[0-9a-fA-F]{32}", cand):
            return cand.decode("ascii").lower()

    # 兜底：任意独立的 32 位 hex 串。
    m = re.search(rb"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])", data)
    if m:
        return m.group(1).decode("ascii").lower()
    return ""


def _resource_image_hash(db: WeChatDB, username: str, local_id) -> str:
    """通过 message_resource.db 的 chat_id + message_local_id 取得真实 .dat fileHash。"""
    if local_id in (None, ""):
        return ""
    rel = _find_db_rel(db, "message_resource.db")
    if not rel:
        return ""

    conn = db._open(rel)
    try:
        row = conn.execute(
            "SELECT rowid FROM ChatName2Id WHERE user_name=? LIMIT 1",
            (username,),
        ).fetchone()
        if not row:
            return ""
        chat_id = row[0]

        info = conn.execute(
            "SELECT packed_info FROM MessageResourceInfo "
            "WHERE chat_id=? AND message_local_id=? LIMIT 1",
            (chat_id, local_id),
        ).fetchone()
        if not info:
            return ""
        return _extract_resource_hash(info[0])
    except Exception:
        return ""
    finally:
        conn.close()


def _index_image_files(db: WeChatDB, username: str) -> dict[str, Path]:
    chat_md5 = hashlib.md5(username.encode("utf-8")).hexdigest()
    base = Path(db.account_dir) / "msg" / "attach" / chat_md5
    if not base.exists():
        return {}

    out = {}
    try:
        for p in base.rglob("*.dat"):
            out.setdefault(p.name.lower(), p)
    except OSError:
        pass
    return out


def _normalize_timestamp(ts) -> int:
    try:
        value = int(ts)
        if value > 10_000_000_000:
            value //= 1000
        return value
    except Exception:
        return 0


def _find_plain_thumbnail(
    db: WeChatDB,
    username: str,
    local_id,
    create_time,
) -> Path | None:
    """查找微信已生成的明文聊天缩略图，不需要图片 AES 密钥。"""
    ts = _normalize_timestamp(create_time)
    if not ts or local_id in (None, ""):
        return None

    chat_md5 = hashlib.md5(username.encode("utf-8")).hexdigest()
    month = datetime.fromtimestamp(ts).strftime("%Y-%m")
    thumb_dir = (
        Path(db.account_dir)
        / "cache"
        / month
        / "Message"
        / chat_md5
        / "Thumb"
    )
    if not thumb_dir.exists():
        return None

    exact = thumb_dir / f"{local_id}_{ts}_thumb.jpg"
    if exact.exists():
        return exact

    # create_time 在部分表中精度/值会略有差异，按 local_id 兜底。
    prefix = f"{local_id}_"
    try:
        hits = [
            p for p in thumb_dir.iterdir()
            if p.is_file() and p.name.startswith(prefix)
        ]
    except OSError:
        return None
    if not hits:
        return None
    try:
        return max(hits, key=lambda p: p.stat().st_mtime)
    except OSError:
        return hits[0]


def _filename_key(name: str) -> str:
    return unicodedata.normalize("NFC", name or "").strip().casefold()


def _filename_loose_key(name: str) -> str:
    """忽略 Windows 重名下载产生的 (1)/(2) 后缀后匹配。"""
    name = unicodedata.normalize("NFC", name or "").strip()
    p = Path(name)
    stem = re.sub(r"\s*[\(（]\d+[\)）]\s*$", "", p.stem)
    return (stem + p.suffix).casefold()


def _index_local_files(db: WeChatDB) -> dict:
    """索引微信可能使用的文件缓存目录；同时建立严格/宽松文件名索引。"""
    roots = [
        Path(db.account_dir) / "msg" / "file",
        Path(db.account_dir) / "FileStorage" / "File",
        Path(db.account_dir) / "file",
    ]
    # 老版本/迁移目录可能还保留 MsgAttach。仅在目录存在时索引。
    msg_attach = Path(db.account_dir) / "FileStorage" / "MsgAttach"
    if msg_attach.exists():
        roots.append(msg_attach)

    exact: dict[str, list[Path]] = {}
    loose: dict[str, list[Path]] = {}
    seen = set()

    for base in roots:
        if not base.exists():
            continue
        try:
            iterator = base.rglob("*")
            for p in iterator:
                if not p.is_file():
                    continue
                try:
                    rp = str(p.resolve())
                except OSError:
                    rp = str(p)
                if rp in seen:
                    continue
                seen.add(rp)
                exact.setdefault(_filename_key(p.name), []).append(p)
                loose.setdefault(_filename_loose_key(p.name), []).append(p)
        except OSError:
            continue

    return {
        "exact": exact,
        "loose": loose,
        "count": len(seen),
        "roots": [str(p) for p in roots if p.exists()],
    }


def _pick_file_candidate(candidates: list[Path], create_time) -> Path | None:
    if not candidates:
        return None
    month = ""
    try:
        value = _normalize_timestamp(create_time)
        if value:
            month = datetime.fromtimestamp(value).strftime("%Y-%m")
    except Exception:
        pass

    if month:
        month_hits = [p for p in candidates if month in p.parts]
        if month_hits:
            candidates = month_hits

    try:
        return max(candidates, key=lambda p: p.stat().st_mtime)
    except OSError:
        return candidates[0]


def _relative_media_path(chat_dir: Path, path: Path) -> str:
    return path.resolve().relative_to(chat_dir.resolve()).as_posix()


def _markdown_href(rel_path: str) -> str:
    return quote(rel_path.replace("\\", "/"), safe="/._-~")




def _ensure_cfg_dword(db: WeChatDB):
    """keys.json 命中时上游不会再提取 cfgDword；媒体导出时主动补取一次。"""
    current = getattr(db, "cfg_dword", None)
    if current:
        return current, None
    try:
        auto = db.extract_master_key()
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not auto:
        return None, "未能从当前微信进程提取 cfgDword"
    master, cfg_dword, _wxid = auto
    if master:
        db.master_key = master
    if cfg_dword:
        db.cfg_dword = cfg_dword
        return cfg_dword, None
    return None, "提取结果中没有 cfgDword"


def _detect_image_keys_fast(md: MediaDownloader):
    """尽量快速获取图片 AES/XOR 密钥，不进入上游 120 秒监控等待。"""
    try:
        templates = md._collect_templates()
        xor_key = md._get_xor_key(templates)
        if xor_key is None:
            dat = md._dbg_last_dat()
            xor_key = md._derive_xor_key(dat) if dat else 0x88

        derived = md._derive_cfg_key()
        if derived:
            return derived[0], xor_key

        aes_key = None
        image_key = getattr(md, "_image_key", None)
        if image_key and md._validate_key(image_key):
            aes_key = image_key
        if not aes_key:
            aes_key = md._load_persisted_key()
        if not aes_key:
            aes_key = md._scan_aes_key(monitor=False)
            if aes_key:
                md._persist_key(aes_key)
        if not aes_key:
            return None
        return aes_key, xor_key
    except Exception:
        return None




def _wxgf_extract_units(buf: bytes):
    starts = []
    i = 4
    n = len(buf)
    while i < n - 3:
        if buf[i:i + 4] == b"\x00\x00\x00\x01":
            starts.append((i, 4))
            i += 4
            continue
        if buf[i:i + 3] == b"\x00\x00\x01":
            starts.append((i, 3))
            i += 3
            continue
        i += 1

    units = []
    for k, (start, prefix_len) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else n
        payload = buf[start + prefix_len:end]
        if len(payload) < 2:
            continue
        if payload[0] & 0x80:
            continue
        units.append(payload)
    return units


def _wxgf_nal_type(unit: bytes) -> int:
    return (unit[0] >> 1) & 0x3F if len(unit) >= 2 else -1


def _wxgf_merge_units(units) -> bytes:
    return b"".join(b"\x00\x00\x00\x01" + u for u in units if len(u) >= 2)


def _wxgf_candidates(buf: bytes):
    units = _wxgf_extract_units(buf)
    candidates = []

    def add(name, data):
        if not data or len(data) < 100:
            return
        if any(existing == data for _, existing in candidates):
            return
        candidates.append((name, data))

    vps_starts = [i for i, u in enumerate(units) if _wxgf_nal_type(u) == 32]
    groups = []
    for gi, start in enumerate(vps_starts):
        end = vps_starts[gi + 1] if gi + 1 < len(vps_starts) else len(units)
        group_units = units[start:end]
        if not group_units:
            continue
        if not any(_wxgf_nal_type(u) in {1, 19, 20} for u in group_units):
            continue
        merged = _wxgf_merge_units(group_units)
        groups.append((gi, merged))

    groups.sort(key=lambda x: len(x[1]), reverse=True)
    for gi, data in groups:
        add(f"group_{gi}", data)

    add("scan_all_nalus", _wxgf_merge_units(units))
    add("raw_skip4", buf[4:])
    return candidates


def _subprocess_no_window():
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    startupinfo.wShowWindow = 0
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        "startupinfo": startupinfo,
    }


def _jpeg_quality_score(path: Path):
    try:
        with Image.open(path) as im:
            im.load()
            rgb = im.convert("RGB")
            rgb.thumbnail((256, 256))
            stat = ImageStat.Stat(rgb)
            contrast = sum(stat.stddev) / 3.0
            gray = rgb.convert("L")
            hist = gray.histogram()
            total = max(1, sum(hist))
            near_white = sum(hist[250:256]) / total
            near_black = sum(hist[0:6]) / total
            uniform = max(near_white, near_black)
            blank = contrast < 2.0 and uniform > 0.985
            score = contrast + (1.0 - uniform) * 50.0
            return score, blank
    except Exception:
        return -1.0, True


def _wxgf_to_jpg_robust(data: bytes):
    if data[:4] != b"wxgf":
        return None

    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

    best = None
    best_score = -1.0

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        for idx, (_name, candidate) in enumerate(_wxgf_candidates(data)):
            src = td_path / f"in_{idx}.hevc"
            dst = td_path / f"out_{idx}.jpg"
            try:
                src.write_bytes(candidate)
                r = subprocess.run(
                    [
                        exe, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "hevc", "-i", str(src),
                        "-vframes", "1", "-q:v", "2",
                        "-f", "image2", str(dst),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                    **_subprocess_no_window(),
                )
            except Exception:
                continue

            if r.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
                continue

            score, blank = _jpeg_quality_score(dst)
            if blank:
                continue

            try:
                jpg = dst.read_bytes()
            except OSError:
                continue

            if jpg[:3] != b"\xff\xd8\xff":
                continue

            if score > best_score:
                best_score = score
                best = jpg

    return best



def _write_image_from_row(
    db: WeChatDB,
    md: MediaDownloader,
    row: dict,
    username: str,
    image_index: dict[str, Path],
    image_dir: Path,
    image_keys,
):
    """优先导出原图；无法解密时回退微信明文缩略图。"""
    local_id = row.get("local_id")

    # 微信 4.x .dat 文件名通常不是 XML md5，优先从 message_resource.db 解析 fileHash。
    file_hash = _resource_image_hash(db, username, local_id)
    if not file_hash:
        file_hash = _extract_media_md5(row)

    dat_path = None
    variant = "original"
    if file_hash:
        # 顺序：高清/原图 _h.dat → 普通压缩图 .dat → 加密缩略图 _t.dat。
        # wechatauto 1.2.4.2/1.2.4.3 已确认 _h.dat 是更高质量来源。
        for suffix, var in (
            ("_h.dat", "high"),
            (".dat", "original"),
            ("_t.dat", "thumbnail-dat"),
        ):
            candidate = image_index.get((file_hash + suffix).lower())
            if candidate is not None:
                dat_path = candidate
                variant = var
                break

    # 找到了 .dat 且有密钥/旧格式可解，就优先输出它。
    dat_reason = None
    if dat_path is not None:
        aes_key = image_keys[0] if image_keys else None
        xor_key = image_keys[1] if image_keys else None

        try:
            with dat_path.open("rb") as fh:
                magic = fh.read(6)
        except OSError as exc:
            magic = b""
            dat_reason = f"图片缓存读取失败：{exc}"

        if not dat_reason:
            if magic == b"\x07\x08\x56\x32\x08\x07" and not image_keys:
                dat_reason = "V2 图片缺少解密密钥"
            else:
                try:
                    data = md.decrypt_image(
                        str(dat_path),
                        aes_key=aes_key,
                        xor_key=xor_key,
                    )
                except Exception as exc:
                    dat_reason = f"图片解密失败：{type(exc).__name__}: {exc}"
                else:
                    if data[:3] == b"\xff\xd8\xff":
                        ext = ".jpg"
                    elif data[:4] == b"\x89PNG":
                        ext = ".png"
                    elif data[:3] == b"GIF":
                        ext = ".gif"
                    elif data[:4] == b"RIFF":
                        ext = ".webp"
                    elif data[:4] == b"wxgf":
                        # 微信 4.x 的 wxgf/HEVC 图片直接取“第一帧”有时会得到纯白图。
                        # 优先使用微信自己已经生成的明文聊天缩略图，稳定性更高，
                        # 且足够用于 Markdown 直接预览；只有没有缩略图时才尝试 ffmpeg。
                        plain_thumb = _find_plain_thumbnail(
                            db,
                            username,
                            local_id,
                            row.get("create_time"),
                        )
                        if plain_thumb is not None:
                            image_dir.mkdir(parents=True, exist_ok=True)
                            seq = row.get("sort_seq") or local_id or "image"
                            lid = local_id or "0"
                            thumb_ext = plain_thumb.suffix.lower() if plain_thumb.suffix else ".jpg"
                            if thumb_ext not in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
                                thumb_ext = ".jpg"
                            out = image_dir / f"{seq}_{lid}_thumb{thumb_ext}"
                            try:
                                shutil.copy2(plain_thumb, out)
                            except OSError as exc:
                                dat_reason = f"wxgf 缩略图复制失败：{exc}"
                            else:
                                return {
                                    "kind": "image",
                                    "path": str(out),
                                    "variant": "thumbnail-cache",
                                    "previewable": True,
                                }, None
                        try:
                            jpg = _wxgf_to_jpg_robust(data)
                        except Exception:
                            jpg = None
                        if jpg is not None:
                            data = jpg
                            ext = ".jpg"
                        else:
                            ext = ".wxgf"
                    else:
                        ext = ".img"

                    image_dir.mkdir(parents=True, exist_ok=True)
                    seq = row.get("sort_seq") or local_id or "image"
                    lid = local_id or "0"
                    suffix = (
                        "_thumb"
                        if variant.startswith("thumbnail")
                        else "_high" if variant == "high" else ""
                    )
                    out = image_dir / f"{seq}_{lid}{suffix}{ext}"
                    try:
                        out.write_bytes(data)
                    except OSError as exc:
                        dat_reason = f"图片写入失败：{exc}"
                    else:
                        return {
                            "kind": "image",
                            "path": str(out),
                            "variant": variant,
                            "previewable": ext.lower()
                            in {".jpg", ".jpeg", ".png", ".gif", ".webp"},
                        }, None

    # 关键兜底：微信聊天缩略图缓存本身是明文 JPEG，不需要图片 AES 密钥。
    thumb = _find_plain_thumbnail(
        db,
        username,
        local_id,
        row.get("create_time"),
    )
    if thumb is not None:
        image_dir.mkdir(parents=True, exist_ok=True)
        seq = row.get("sort_seq") or local_id or "image"
        lid = local_id or "0"
        ext = thumb.suffix.lower() if thumb.suffix else ".jpg"
        if ext not in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
            ext = ".jpg"
        out = image_dir / f"{seq}_{lid}_thumb{ext}"
        try:
            shutil.copy2(thumb, out)
        except OSError as exc:
            return None, f"缩略图复制失败：{exc}"
        return {
            "kind": "image",
            "path": str(out),
            "variant": "thumbnail-cache",
            "previewable": True,
        }, None

    if not file_hash:
        return None, "未从 message_resource/消息字段解析到图片 fileHash，且无明文缩略图"
    if dat_path is None:
        return None, "已解析图片 fileHash，但本机 attach 目录没有对应 .dat，且无明文缩略图"
    return None, dat_reason or "图片缓存存在但无法导出"



def _file_name_candidates(
    md: MediaDownloader,
    row: dict,
    parsed_content: str,
) -> list[str]:
    """同时使用 appmsg 标题和 message_resource 文件名，避免单一路径误判。"""
    names = []

    if parsed_content.startswith("[文件]"):
        title = parsed_content[len("[文件]"):].strip()
        if title:
            names.append(safe_file_name(title, "file"))

    media_row = {"server_id": row.get("server_id")}
    try:
        resource_name = md._file_name(media_row)
    except Exception:
        resource_name = None
    if resource_name:
        resource_name = safe_file_name(resource_name, "file")
        if resource_name not in names:
            names.append(resource_name)

    return names


def _copy_file_from_row(
    md: MediaDownloader,
    row: dict,
    parsed_content: str,
    file_index: dict,
    file_dir: Path,
):
    names = _file_name_candidates(md, row, parsed_content)
    if not names:
        return None, "未从文件消息中解析到文件名"

    exact = file_index.get("exact", {})
    loose = file_index.get("loose", {})
    src = None
    matched_name = None

    # 先严格匹配；再兼容 Windows 下载重名时自动变成 xxx(1).ext。
    for name in names:
        candidates = exact.get(_filename_key(name), [])
        src = _pick_file_candidate(candidates, row.get("create_time"))
        if src is not None:
            matched_name = name
            break

    if src is None:
        for name in names:
            candidates = loose.get(_filename_loose_key(name), [])
            src = _pick_file_candidate(candidates, row.get("create_time"))
            if src is not None:
                matched_name = src.name
                break

    if src is None:
        shown = " / ".join(names)
        roots = file_index.get("roots", [])
        if not roots:
            return None, f"没有找到微信本地文件缓存目录；消息文件名：{shown}"
        return None, f"缓存目录中未匹配到文件：{shown}"

    file_dir.mkdir(parents=True, exist_ok=True)
    seq = row.get("sort_seq") or row.get("local_id") or "file"
    lid = row.get("local_id") or "0"
    out_name = safe_file_name(src.name or matched_name or names[0], "file")
    out = file_dir / f"{seq}_{lid}_{out_name}"

    try:
        if out.exists():
            out = file_dir / f"{seq}_{lid}_{src.stat().st_size}_{out_name}"
        shutil.copy2(src, out)
    except OSError as exc:
        return None, f"文件复制失败：{exc}"

    return {
        "kind": "file",
        "path": str(out),
        "name": src.name or matched_name or names[0],
        "previewable": False,
    }, None


def _media_label(media: dict) -> str:
    return {
        "image": "图片",
        "file": "文件",
        "voice": "语音",
        "video": "视频",
    }.get(media.get("kind"), "附件")


def _voice_transcript(row: dict) -> str:
    """读取微信本机已存在的语音转文字。

    微信 4.x 不同小版本/消息形态可能把转写放在 message_content、
    source、compress_content 或 packed_info_data 中，因此这里统一扫描。
    """
    values = (
        row.get("message_content"),
        row.get("source"),
        row.get("compress_content"),
        row.get("packed_info_data"),
    )

    for value in values:
        if value in (None, b"", ""):
            continue

        candidates = []
        decoded = decode_blob(value)
        if decoded:
            candidates.append(decoded)
            unescaped = html.unescape(decoded)
            if unescaped != decoded:
                candidates.append(unescaped)

        if isinstance(value, (bytes, bytearray, memoryview)):
            raw_text = bytes(value).decode("utf-8", errors="ignore").replace("\x00", "")
            if raw_text and raw_text not in candidates:
                candidates.append(raw_text)

        for text_value in candidates:
            if not text_value:
                continue

            # 标准 XML: <voicetrans transtext="..." ... />
            if "voicetrans" in text_value.lower():
                root = xml_root(text_value)
                if root is not None:
                    node = root.find(".//voicetrans")
                    if node is not None:
                        transcript = clean_text(
                            node.get("transtext")
                            or node.get("text")
                            or node.text
                            or ""
                        )
                        if transcript:
                            return transcript

            patterns = (
                r'transtext\s*=\s*["\'](.*?)["\']',
                r'"transtext"\s*:\s*"((?:\\.|[^"])*)"',
                r"'transtext'\s*:\s*'((?:\\.|[^'])*)'",
                r'voice[_-]?trans(?:cript|text)\s*[:=]\s*["\'](.*?)["\']',
            )
            for pattern in patterns:
                hit = re.search(pattern, text_value, re.I | re.S)
                if not hit:
                    continue
                transcript = hit.group(1)
                try:
                    transcript = bytes(transcript, "utf-8").decode("unicode_escape")
                except Exception:
                    pass
                transcript = clean_text(transcript)
                if transcript:
                    return transcript

    return ""


def _voice_data_from_row(db: WeChatDB, username: str, row: dict):
    server_id = row.get("server_id")
    local_id = row.get("local_id")
    create_time = _normalize_timestamp(row.get("create_time"))

    for item in getattr(db, "_db_files", []):
        if len(item) < 2:
            continue
        rel, path = item[0], item[1]
        if not Path(path).name.lower().startswith("media_"):
            continue
        conn = db._open(rel)
        try:
            has_name = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'"
            ).fetchone()
            has_voice = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='VoiceInfo'"
            ).fetchone()
            if not has_name or not has_voice:
                continue
            cid = conn.execute(
                "SELECT rowid FROM Name2Id WHERE user_name=? LIMIT 1", (username,)
            ).fetchone()
            if not cid:
                continue
            chat_id = cid[0]
            cols = table_columns(conn, "VoiceInfo")
            attempts = []
            if server_id not in (None, "") and "svr_id" in cols:
                attempts.append(("chat_name_id=? AND svr_id=?", [chat_id, server_id]))
            if local_id not in (None, "") and "local_id" in cols:
                attempts.append(("chat_name_id=? AND local_id=?", [chat_id, local_id]))
            if create_time and "create_time" in cols:
                attempts.append(("chat_name_id=? AND create_time=?", [chat_id, create_time]))
            for where, params in attempts:
                found = conn.execute(
                    f"SELECT voice_data FROM VoiceInfo WHERE {where} "
                    "AND voice_data IS NOT NULL LIMIT 1",
                    params,
                ).fetchone()
                if found and found[0]:
                    return bytes(found[0]), None
        except Exception:
            continue
        finally:
            conn.close()
    return None, "media_*.db 中没有匹配到 VoiceInfo.voice_data"


def _runtime_resource(*parts) -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)
    else:
        base = Path(__file__).resolve().parent
    return base.joinpath(*parts)


def _find_rust_silk() -> Path | None:
    candidates = [
        _runtime_resource("tools", "rust-silk.exe"),
        Path(__file__).resolve().parent / "tools" / "rust-silk.exe",
        _persistent_app_data_dir() / "tools" / "rust-silk.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    found = shutil.which("rust-silk")
    return Path(found) if found else None


def rust_silk_status():
    exe = _find_rust_silk()
    if exe is None:
        return False, "未找到 rust-silk 语音解码器"
    return True, str(exe)


def install_rust_silk(progress=None):
    """从官方 Release 下载固定版本 rust-silk，并校验压缩包 SHA-256。"""
    def log(message):
        if progress:
            progress(message)

    if os.name != "nt":
        raise RuntimeError("rust-silk 自动安装目前只支持 Windows")

    existing = _find_rust_silk()
    if existing is not None:
        log(f"rust-silk 已存在：{existing}")
        return str(existing)

    target = _persistent_app_data_dir() / "tools" / "rust-silk.exe"
    target.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="wechat-chat-export-rust-silk-") as td:
        td = Path(td)
        archive = td / "rust-silk.zip"
        extracted = td / "rust-silk.exe"

        log("正在从官方 GitHub Release 下载 rust-silk v0.1.3…")
        request = urllib.request.Request(
            RUST_SILK_URL,
            headers={"User-Agent": f"WeChat-Chat-Export-for-LLM/{APP_VERSION}"},
        )
        with urllib.request.urlopen(request, timeout=60) as response, archive.open("wb") as f:
            shutil.copyfileobj(response, f)

        actual = _sha256_file(archive).lower()
        if actual != RUST_SILK_ZIP_SHA256:
            raise RuntimeError(
                "rust-silk SHA-256 校验失败。"
                f"期望 {RUST_SILK_ZIP_SHA256}，实际 {actual}"
            )
        log("rust-silk 下载完成，SHA-256 校验通过。")

        with zipfile.ZipFile(archive, "r") as zf:
            member = next(
                (
                    name for name in zf.namelist()
                    if Path(name).name.lower() == "rust-silk.exe"
                ),
                None,
            )
            if member is None:
                raise RuntimeError("下载包里没有找到 rust-silk.exe")
            with zf.open(member) as src, extracted.open("wb") as dst:
                shutil.copyfileobj(src, dst)

        temp_target = target.with_suffix(".exe.tmp")
        shutil.copy2(extracted, temp_target)
        os.replace(temp_target, target)

    log(f"rust-silk 已安装：{target}")
    return str(target)


def _decode_silk_to_wav(silk_path: Path, wav_path: Path):
    exe = _find_rust_silk()
    if exe is None:
        return False, "未找到 rust-silk 解码器；已保留原始 SILK"
    try:
        result = subprocess.run(
            [
                str(exe), "decode",
                "-i", str(silk_path),
                "-o", str(wav_path),
                "--tolerant", "skip",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            **_subprocess_no_window(),
        )
    except Exception as exc:
        return False, f"rust-silk 启动失败：{type(exc).__name__}: {exc}"
    if result.returncode == 0 and wav_path.exists() and wav_path.stat().st_size > 44:
        return True, None
    err = result.stderr.decode("utf-8", "ignore").strip()
    return False, f"SILK→WAV 失败：{err[:300] or '未知错误'}"


def _write_voice_from_row(db, row, username, voice_dir: Path):
    data, reason = _voice_data_from_row(db, username, row)
    transcript = _voice_transcript(row)
    if not data:
        return None, reason, transcript

    voice_dir.mkdir(parents=True, exist_ok=True)
    seq = row.get("sort_seq") or row.get("local_id") or "voice"
    lid = row.get("local_id") or "0"
    silk_path = voice_dir / f"{seq}_{lid}.silk"
    try:
        silk_path.write_bytes(data)
    except OSError as exc:
        return None, f"写入 SILK 失败：{exc}", transcript

    wav_path = voice_dir / f"{seq}_{lid}.wav"
    decoded, decode_reason = _decode_silk_to_wav(silk_path, wav_path)

    # 对普通用户只保留可直接播放的 WAV。
    # SILK 仅在 WAV 解码失败时作为兜底保留。
    if decoded:
        try:
            silk_path.unlink(missing_ok=True)
        except OSError:
            pass

    media = {
        "kind": "voice",
        "path": str(wav_path if decoded else silk_path),
        "silk_path": None if decoded else str(silk_path),
        "format": "wav" if decoded else "silk",
        "decoded": decoded,
        "transcript": transcript,
        "voice_sha256": hashlib.sha256(data).hexdigest(),
        "previewable": False,
    }
    return media, decode_reason, transcript



SENSEVOICE_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2"
)
SENSEVOICE_MODEL_SHA256 = "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"


def _persistent_app_data_dir() -> Path:
    """长期数据放在用户应用数据目录，不混进导出文件夹。"""
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "WeChat-Chat-Export-for-LLM"
    return Path.home() / ".wechat-chat-export-for-llm"


def _persistent_sensevoice_dir() -> Path:
    """模型放在用户目录，避免 PyInstaller onefile 每次启动后丢失。"""
    return _persistent_app_data_dir() / "models" / "sensevoice"


def _persistent_asr_cache_path() -> Path:
    return _persistent_app_data_dir() / "cache" / "voice_asr_cache.json"


def _find_sensevoice_model():
    """返回本地 SenseVoice 模型与 tokens 路径。"""
    persistent = _persistent_sensevoice_dir()
    candidates = [
        (persistent / "model.int8.onnx", persistent / "tokens.txt"),
        (
            _runtime_resource("tools", "asr", "sensevoice", "model.int8.onnx"),
            _runtime_resource("tools", "asr", "sensevoice", "tokens.txt"),
        ),
        (
            Path(__file__).resolve().parent / "tools" / "asr" / "sensevoice" / "model.int8.onnx",
            Path(__file__).resolve().parent / "tools" / "asr" / "sensevoice" / "tokens.txt",
        ),
    ]
    for model, tokens in candidates:
        if model.exists() and tokens.exists():
            return model, tokens
    return None, None


def _local_asr_runtime_status():
    try:
        import sherpa_onnx  # noqa: F401
        import soundfile  # noqa: F401
    except Exception as exc:
        return False, f"本地语音识别运行库不可用：{type(exc).__name__}: {exc}"
    return True, ""


def local_asr_status():
    """供 GUI/CLI 在开始导出前检查本地语音识别。"""
    ok, reason = _local_asr_runtime_status()
    if not ok:
        return False, reason
    model, tokens = _find_sensevoice_model()
    if not model or not tokens:
        return False, "未安装 SenseVoice 本地语音识别模型"
    return True, ""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def install_local_asr_model(progress=None):
    """显式下载并安装 SenseVoice Small Int8 模型。不会上传聊天内容。"""
    def log(message):
        if progress:
            progress(message)

    ok, reason = _local_asr_runtime_status()
    if not ok:
        raise RuntimeError(reason)

    existing_model, existing_tokens = _find_sensevoice_model()
    if existing_model and existing_tokens:
        if _sha256_file(existing_model).lower() == SENSEVOICE_MODEL_SHA256:
            log("SenseVoice 模型已经安装，无需重复下载。")
            return str(existing_model)

    target_dir = _persistent_sensevoice_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="wechat-chat-export-asr-") as td:
        td = Path(td)
        archive = td / "sensevoice.tar.bz2"
        log("正在下载 SenseVoice Small Int8 模型（约 230 MB）…")

        request = urllib.request.Request(
            SENSEVOICE_MODEL_URL,
            headers={"User-Agent": f"WeChat-Chat-Export-for-LLM/{APP_VERSION}"},
        )
        with urllib.request.urlopen(request, timeout=60) as response, archive.open("wb") as f:
            total = int(response.headers.get("Content-Length") or 0)
            downloaded = 0
            last_percent = -10
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if total:
                    percent = int(downloaded * 100 / total)
                    if percent >= last_percent + 10:
                        last_percent = (percent // 10) * 10
                        log(f"模型下载：{min(percent, 100)}%")

        log("正在解压模型…")
        model_tmp = td / "model.int8.onnx"
        tokens_tmp = td / "tokens.txt"
        license_tmp = td / "MODEL_LICENSE"
        readme_tmp = td / "MODEL_README.md"

        wanted = {
            "model.int8.onnx": model_tmp,
            "tokens.txt": tokens_tmp,
            "LICENSE": license_tmp,
            "README.md": readme_tmp,
        }
        found = set()
        with tarfile.open(archive, "r:bz2") as tf:
            for member in tf.getmembers():
                name = Path(member.name).name
                if name not in wanted or name in found or not member.isfile():
                    continue
                source = tf.extractfile(member)
                if source is None:
                    continue
                with source, wanted[name].open("wb") as dst:
                    shutil.copyfileobj(source, dst)
                found.add(name)

        if not model_tmp.exists() or not tokens_tmp.exists():
            raise RuntimeError("下载的模型包缺少 model.int8.onnx 或 tokens.txt")

        actual = _sha256_file(model_tmp).lower()
        if actual != SENSEVOICE_MODEL_SHA256:
            raise RuntimeError(
                "SenseVoice 模型校验失败。"
                f"\n预期 SHA-256：{SENSEVOICE_MODEL_SHA256}"
                f"\n实际 SHA-256：{actual}"
            )

        log("模型校验通过，正在安装…")
        for src_file, dest_name in (
            (model_tmp, "model.int8.onnx"),
            (tokens_tmp, "tokens.txt"),
            (license_tmp, "MODEL_LICENSE"),
            (readme_tmp, "MODEL_README.md"),
        ):
            if not src_file.exists():
                continue
            tmp_dest = target_dir / (dest_name + ".tmp")
            shutil.copy2(src_file, tmp_dest)
            os.replace(tmp_dest, target_dir / dest_name)

    log("SenseVoice 本地语音识别模型安装完成。")
    return str(target_dir / "model.int8.onnx")


def _create_local_asr_recognizer():
    ok, reason = local_asr_status()
    if not ok:
        raise RuntimeError(reason)

    import sherpa_onnx

    model, tokens = _find_sensevoice_model()
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model),
        tokens=str(tokens),
        num_threads=4,
        language="auto",
        use_itn=True,
        debug=False,
        provider="cpu",
    )


def _asr_result_text(result) -> str:
    text = getattr(result, "text", None)
    if isinstance(text, str):
        return clean_text(text)

    if isinstance(result, str):
        raw = result.strip()
    else:
        raw = str(result).strip()

    if not raw:
        return ""

    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("text"), str):
            return clean_text(obj["text"])
    except Exception:
        pass

    return clean_text(raw)


def _transcribe_wav_local(recognizer, wav_path: Path):
    try:
        import soundfile as sf

        audio, sample_rate = sf.read(
            str(wav_path),
            dtype="float32",
            always_2d=True,
        )
        if len(audio) == 0:
            return "", "WAV 没有音频采样"

        # 微信语音通常是单声道；若遇到多声道则平均为单声道。
        if audio.shape[1] == 1:
            samples = audio[:, 0]
        else:
            samples = audio.mean(axis=1)

        stream = recognizer.create_stream()
        stream.accept_waveform(int(sample_rate), samples)
        recognizer.decode_stream(stream)
        text = _asr_result_text(stream.result)
        if not text:
            return "", "本地语音识别未返回文字"
        return text, None
    except Exception as exc:
        return "", f"本地语音识别失败：{type(exc).__name__}: {exc}"


def _read_asr_cache_file(path: Path) -> dict:
    try:
        if path.exists():
            with path.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {
                    str(k): str(v)
                    for k, v in data.items()
                    if isinstance(k, str) and isinstance(v, str) and v.strip()
                }
    except Exception:
        pass
    return {}


def _load_asr_cache(out_root: Path):
    """读取长期 ASR 缓存，并兼容迁移 v1.3.0 发布前测试版的旧缓存位置。"""
    path = _persistent_asr_cache_path()
    cache = _read_asr_cache_file(path)

    legacy_path = out_root / ".voice_asr_cache.json"
    legacy_cache = _read_asr_cache_file(legacy_path)
    if legacy_cache:
        changed = False
        for key, value in legacy_cache.items():
            if key not in cache:
                cache[key] = value
                changed = True

        if changed or not path.exists():
            _save_asr_cache(path, cache)

        # 成功写入新位置后再移除旧缓存，让 exports 保持干净。
        try:
            if path.exists():
                legacy_path.unlink(missing_ok=True)
        except OSError:
            pass

    return path, cache


def _save_asr_cache(path: Path, cache: dict):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        # 缓存失败不能影响聊天导出本身。
        pass


def _finder_text(node, path: str) -> str:
    if node is None:
        return ""
    return clean_text(node.findtext(path) or "")


def _parse_finder_feed(text: str):
    """解析 appmsg type 51 / finderFeed，保留后续定位媒体所需字段。

    这里只做本地解析，不发起任何网络请求。
    """
    root = xml_root(text)
    if root is None:
        return None

    appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    if appmsg is None:
        appmsg = root.find(".//appmsg")
    if appmsg is None:
        return None

    app_type = clean_text(appmsg.findtext("type") or "")
    finder = appmsg.find("finderFeed")
    if finder is None:
        finder = appmsg.find(".//finderFeed")
    if finder is None:
        return None

    media_items = []
    for media in finder.findall("./mediaList/media"):
        item = {
            "media_type": _finder_text(media, "mediaType"),
            "url": _finder_text(media, "url"),
            "thumb_url": _finder_text(media, "thumbUrl"),
            "cover_url": _finder_text(media, "coverUrl"),
            "full_cover_url": _finder_text(media, "fullCoverUrl"),
            "width": _finder_text(media, "width"),
            "height": _finder_text(media, "height"),
            "video_play_duration": _finder_text(media, "videoPlayDuration"),
        }
        item = {k: v for k, v in item.items() if v not in ("", None)}
        if item:
            media_items.append(item)

    mega = finder.find("megaVideo")
    result = {
        "appmsg_type": app_type or None,
        "object_id": _finder_text(finder, "objectId") or None,
        "object_nonce_id": _finder_text(finder, "objectNonceId") or None,
        "feed_type": _finder_text(finder, "feedType") or None,
        "nickname": _finder_text(finder, "nickname") or None,
        "username": _finder_text(finder, "username") or None,
        "avatar": _finder_text(finder, "avatar") or None,
        "desc": _finder_text(finder, "desc") or None,
        "media_count": _finder_text(finder, "mediaCount") or None,
        "media": media_items,
        "mega_video": {
            "object_id": _finder_text(mega, "objectId") or None,
            "object_nonce_id": _finder_text(mega, "objectNonceId") or None,
        } if mega is not None else None,
    }
    return result


def _finder_feed_from_row(row: dict):
    for value in (
        row.get("message_content"),
        row.get("compress_content"),
        row.get("source"),
    ):
        text = decode_blob(value)
        if not text or "finderFeed" not in text:
            continue
        parsed = _parse_finder_feed(text)
        if parsed:
            return parsed
    return None


def _add_video_id(out: list[str], value):
    if value is None:
        return
    value = str(value).strip().lower()
    if re.fullmatch(r"[0-9a-f]{32}", value) and value not in out:
        out.append(value)


def _collect_video_ids(row: dict, finder_feed=None) -> list[str]:
    """收集可能对应本机视频文件名的标识，按可靠程度排序。"""
    ids: list[str] = []

    # 视频号 media URL 中常见 m=<32hex> / md5=<32hex>。
    if finder_feed:
        for media in finder_feed.get("media") or []:
            for key in ("url", "thumb_url", "cover_url", "full_cover_url"):
                value = media.get(key)
                if not value:
                    continue
                for hit in re.finditer(
                    r"(?i)(?:[?&](?:m|md5)=)([0-9a-f]{32})(?:[&#]|$)",
                    str(value),
                ):
                    _add_video_id(ids, hit.group(1))

                # 有些链接/路径直接以 hash 作为文件名。
                path_part = str(value).split("?", 1)[0].replace("\\", "/")
                stem = Path(path_part.rsplit("/", 1)[-1]).stem
                if stem.lower().endswith("_raw"):
                    stem = stem[:-4]
                _add_video_id(ids, stem)

    # 普通视频 / packed_info 的现有逻辑扩展为“收集全部”，不再只取第一个。
    for value in (
        row.get("packed_info_data"),
        row.get("message_content"),
        row.get("compress_content"),
        row.get("source"),
    ):
        if value in (None, b"", ""):
            continue
        if isinstance(value, (bytes, bytearray, memoryview)):
            data = bytes(value)
            for hit in re.finditer(
                rb"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])",
                data,
            ):
                _add_video_id(ids, hit.group(1).decode("ascii"))
        else:
            text = str(value)
            for hit in re.finditer(
                r"(?i)(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])",
                text,
            ):
                _add_video_id(ids, hit.group(1))

    return ids


def _extract_video_id(row: dict) -> str:
    """向后兼容旧调用：返回第一个候选视频标识。"""
    ids = _collect_video_ids(row)
    return ids[0] if ids else ""

def _index_video_files(db: WeChatDB, username: str | None = None):
    """索引普通视频目录，并补充当前会话 attach/.../Video 目录。

    同时把 `<hash>_raw.mp4` 以 `<hash>` 作为别名加入索引。
    """
    account = Path(db.account_dir)
    roots = [
        account / "msg" / "video",
        account / "video",
        account / "FileStorage" / "Video",
    ]

    if username:
        chat_md5 = hashlib.md5(username.encode("utf-8")).hexdigest()
        chat_attach = account / "msg" / "attach" / chat_md5
        if chat_attach.exists():
            roots.append(chat_attach)

    allowed_exts = {
        ".mp4", ".mov", ".mkv", ".avi",
        ".flv", ".wmv", ".webm", ".m4v", ".3gp",
    }
    index: dict[str, list[Path]] = {}
    seen = set()

    for root in roots:
        if not root.exists():
            continue
        try:
            for p in root.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in allowed_exts:
                    continue

                try:
                    unique = str(p.resolve())
                except OSError:
                    unique = str(p)
                if unique in seen:
                    continue
                seen.add(unique)

                stem = p.stem.casefold()
                keys = {stem}
                if stem.endswith("_raw"):
                    keys.add(stem[:-4])

                for hit in re.finditer(
                    r"(?i)(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])",
                    stem,
                ):
                    keys.add(hit.group(1).lower())

                for key in keys:
                    if key:
                        index.setdefault(key, []).append(p)
        except OSError:
            continue

    return {
        "by_stem": index,
        "count": len(seen),
        "roots": [str(p) for p in roots if p.exists()],
    }

def _pick_video_candidate(candidates: list[Path], create_time) -> Path | None:
    if not candidates:
        return None

    unique = []
    seen = set()
    for p in candidates:
        key = str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    candidates = unique

    ts = _normalize_timestamp(create_time)
    if ts:
        month = datetime.fromtimestamp(ts).strftime("%Y-%m")
        month_hits = [p for p in candidates if month in p.parts]
        if month_hits:
            candidates = month_hits

    def score(path: Path):
        # 普通播放版优先于 _raw；同类时再取更大、更新的文件。
        regular = 0 if path.stem.casefold().endswith("_raw") else 1
        try:
            stat = path.stat()
            return regular, stat.st_size, stat.st_mtime
        except OSError:
            return regular, 0, 0

    try:
        return max(candidates, key=score)
    except Exception:
        return candidates[0]


def _write_video_from_row(
    row,
    video_index,
    video_dir: Path,
    finder_feed=None,
):
    ids = _collect_video_ids(row, finder_feed=finder_feed)
    src = None
    matched_id = None

    for vid in ids:
        candidates = video_index.get("by_stem", {}).get(vid.casefold(), [])
        src = _pick_video_candidate(candidates, row.get("create_time"))
        if src is not None:
            matched_id = vid
            break

    if src is None:
        if finder_feed:
            if ids:
                return None, (
                    "视频号信息已解析；当前本地只读导出无法获得与视频 URL "
                    "配对的解密信息，因此未导出视频本体。"
                    "不会自动联网下载或猜测缓存文件"
                    f"（候选标识：{' / '.join(ids[:3])}）"
                )
            return None, (
                "视频号信息已解析；当前本地只读导出无法获得可靠的视频资源标识"
                "及配对解密信息，因此未导出视频本体。"
                "不会自动联网下载或猜测缓存文件"
            )

        if ids:
            return None, f"本机没有找到视频缓存：{' / '.join(ids[:3])}"
        return None, "没有从消息中解析到视频标识"

    video_dir.mkdir(parents=True, exist_ok=True)
    seq = row.get("sort_seq") or row.get("local_id") or "video"
    lid = row.get("local_id") or "0"
    ext = src.suffix.lower() if src.suffix else ".mp4"
    out = video_dir / f"{seq}_{lid}{ext}"

    try:
        shutil.copy2(src, out)
    except OSError as exc:
        return None, f"复制视频失败：{exc}"

    return {
        "kind": "video",
        "path": str(out),
        "format": ext.lstrip("."),
        "source": "finder_feed" if finder_feed else "video_message",
        "matched_id": matched_id,
        "source_variant": "raw" if src.stem.casefold().endswith("_raw") else "play",
        "previewable": False,
    }, None

def _relativize_media(chat_dir: Path, media: dict):
    for key in ("path", "silk_path"):
        value = media.get(key)
        if not value:
            continue
        try:
            media[key] = _relative_media_path(chat_dir, Path(value))
        except Exception:
            pass
    media["available"] = True
    return media


def _write_txt(parsed: list[dict], path: Path, is_group: bool, target_name: str, time_ranges=None):
    with path.open("w", encoding="utf-8-sig", newline="\n") as f:
        f.write(f"WeChat Chat Export for LLM v{APP_VERSION}\n")
        f.write(f"会话类型：{'群聊' if is_group else '私聊'}\n")
        f.write(f"会话名称：{target_name}\n")
        if time_ranges:
            f.write(f"导出时间段（{len(time_ranges)} 段，仅包含这些时间内的消息）：\n")
            for index, item in enumerate(time_ranges, 1):
                f.write(f"  {index}. {item.label}\n")
        f.write(f"消息总数：{len(parsed)}\n")
        f.write("=" * 70 + "\n\n")
        last_date = None
        last_range = None
        show_ranges = bool(time_ranges) and len(time_ranges) > 1
        for m in parsed:
            date = m["time"][:10] if len(m["time"]) >= 10 else ""
            range_index = m.get("range_index")
            if show_ranges and range_index and range_index != last_range:
                if last_range is not None:
                    f.write("\n…… 中间时段的消息未导出 ……\n\n")
                label = time_ranges[range_index - 1].label
                f.write(f"########## 时间段 {range_index}/{len(time_ranges)}：{label} ##########\n\n")
                last_range = range_index
                last_date = None
            if date and date != last_date:
                if last_date is not None:
                    f.write("\n")
                f.write(f"========== {date} ==========\n\n")
                last_date = date
            f.write(f"{m['time']} | {m['sender']}：{m['content'] or '[' + m['type'] + ']'}\n")
            media = m.get("media")
            if media and media.get("available") and media.get("path"):
                f.write(f"    ↳ {_media_label(media)}：{media['path']}\n")
            transcript = m.get("transcript") or (media or {}).get("transcript")
            if transcript:
                source = m.get("transcript_source") or (media or {}).get("transcript_source")
                label = "转文字（本地识别）" if source == "local_asr" else "转文字"
                f.write(f"    ↳ {label}：{transcript}\n")


def _md_message_content(content: str) -> str:
    return (content or "").replace("\n", "  \n")


def _write_markdown(parsed: list[dict], path: Path, is_group: bool, target_name: str, time_ranges=None):
    with path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(f"# {target_name}\n\n")
        f.write(f"- 导出器：WeChat Chat Export for LLM v{APP_VERSION}\n")
        f.write(f"- 会话类型：{'群聊' if is_group else '私聊'}\n")
        if time_ranges:
            f.write(f"- 导出时间段（{len(time_ranges)} 段，仅包含这些时间内的消息）：\n")
            for index, item in enumerate(time_ranges, 1):
                f.write(f"  {index}. {item.label}\n")
        f.write(f"- 消息总数：{len(parsed)}\n\n")
        last_date = None
        last_range = None
        show_ranges = bool(time_ranges) and len(time_ranges) > 1
        for m in parsed:
            date = m["time"][:10] if len(m["time"]) >= 10 else ""
            time_only = m["time"][11:19] if len(m["time"]) >= 19 else m["time"]
            range_index = m.get("range_index")
            if show_ranges and range_index and range_index != last_range:
                if last_range is not None:
                    f.write("\n*…… 中间时段的消息未导出 ……*\n")
                label = time_ranges[range_index - 1].label
                f.write(f"\n---\n\n**时间段 {range_index}/{len(time_ranges)}：{label}**\n")
                last_range = range_index
                last_date = None
            if date and date != last_date:
                f.write(f"\n## {date}\n\n")
                last_date = date
            content = _md_message_content(m["content"] or f"[{m['type']}]")
            f.write(f"**{time_only} | {m['sender']}：** {content}\n\n")
            media = m.get("media")
            if media and media.get("available") and media.get("path"):
                href = _markdown_href(media["path"])
                kind = media.get("kind")
                if kind == "image":
                    if media.get("previewable"):
                        alt = "图片"
                        if str(media.get("variant") or "").startswith("thumbnail"):
                            alt = "图片（缩略图）"
                        safe_alt = html.escape(alt, quote=True)
                        f.write(f'<img src="{href}" alt="{safe_alt}" width="640">\n\n')
                    else:
                        f.write(f"[打开图片文件]({href})\n\n")
                elif kind == "file":
                    label = (media.get("name") or Path(media["path"]).name).replace("[", "\\[").replace("]", "\\]")
                    f.write(f"[文件：{label}]({href})\n\n")
                elif kind == "voice":
                    label = "播放语音（WAV）" if media.get("decoded") else "打开语音文件（SILK）"
                    f.write(f"[{label}]({href})\n\n")
                elif kind == "video":
                    f.write(f"[播放视频]({href})\n\n")
            transcript = m.get("transcript") or (media or {}).get("transcript")
            if transcript:
                source = m.get("transcript_source") or (media or {}).get("transcript_source")
                label = "语音转文字（本地识别）" if source == "local_asr" else "语音转文字"
                f.write(f"> {label}：{_md_message_content(transcript)}\n\n")


def _export_chat_impl(
    keyword: str | None = None,
    out_root="exports",
    progress=None,
    export_images=False,
    export_files=False,
    export_voices=False,
    export_videos=False,
    transcribe_voices=False,
    db_dir=None,
    workdir=None,
    db=None,
    contact=None,
    folder_name=None,
    index_cache=None,
    time_ranges=None,
):
    def log(msg):
        if progress:
            progress(msg)

    if transcribe_voices:
        export_voices = True

    if db is None:
        if db_dir:
            db_dir = resolve_db_dir(db_dir)
            log(f"正在连接微信本地数据库…（指定目录：{db_dir}）")
        else:
            log("正在连接微信本地数据库…")
        db = WeChatDB(db_dir=db_dir, workdir=workdir)

    if contact is not None:
        username = contact["username"]
        target_name = contact.get("name") or username
    elif keyword:
        target = find_contact(db, keyword)
        username = target["username"]
        target_name = target.get("remark") or target.get("nick_name") or keyword
    else:
        raise ValueError("必须提供会话关键词或已解析的联系人。")
    is_group = username.endswith("@chatroom")
    log(f"已识别：{'群聊' if is_group else '私聊'} · {target_name}")
    log("正在读取消息…")
    rows = load_rows(db, username)
    if not rows:
        raise EmptyConversationError("没有读取到该会话的消息。")

    time_ranges = list(time_ranges or [])
    if time_ranges:
        total_rows = len(rows)
        rows, unknown_time = filter_rows_by_ranges(
            rows, time_ranges,
            lambda r: _normalize_timestamp(r.get("create_time")),
        )
        log(
            f"按 {len(time_ranges)} 个时间段筛选：保留 {len(rows)}/{total_rows} 条消息。"
        )
        if unknown_time:
            log(f"另有 {unknown_time} 条消息缺少有效时间，无法判断是否在时间段内，未导出。")
        if not rows:
            raise EmptyConversationError(
                f"该会话在所选时间段（{describe_ranges(time_ranges)}）内没有消息"
                f"（共 {total_rows} 条消息都不在范围内或缺少有效时间）。"
            )

    out_root = Path(out_root)
    chat_dir = out_root / safe_folder_name(folder_name or target_name)
    chat_dir.mkdir(parents=True, exist_ok=True)

    cache = index_cache if index_cache is not None else {}
    if "identity_bundle" in cache:
        self_username, nicks = cache["identity_bundle"]
    else:
        self_info = db.get_self_info()
        # get_self_info already uses the dependency's account-directory normalization.
        # Compare its stable username exactly; never strip suffixes from message IDs.
        self_username = _identity_username(self_info.get("username"))
        nicks = db._nickname_index()
        cache["identity_bundle"] = (self_username, nicks)
    parsed = []
    type_counts = {}
    sender_counts = Counter()

    for idx, row in enumerate(rows, 1):
        raw_type = row.get("local_type")
        t = low_type(raw_type)
        type_counts[str(t)] = type_counts.get(str(t), 0) + 1
        identity, used_group_prefix = resolve_sender(
            row, is_group, username, target_name, nicks, self_username,
        )
        sender_counts[identity["sender_status"]] += 1
        content = parse_content(raw_type, row.get("message_content"), row.get("compress_content"), group_prefix_strip=(is_group and used_group_prefix))
        transcript = _voice_transcript(row) if t == 34 else ""
        finder_feed = _finder_feed_from_row(row) if t == 49 else None
        parsed.append({
            "local_id": row.get("local_id"),
            "server_id": _json_message_id(row.get("server_id")),
            "source_db": row.get("_db_rel"),
            "real_sender_id": _json_message_id(row.get("real_sender_id")),
            "type": "视频号" if finder_feed else TYPE_LABEL.get(t, str(t)),
            "type_code": raw_type,
            **identity,
            "time": fmt_time(row.get("create_time")),
            "content": content,
            "sort_seq": row.get("sort_seq"),
            "transcript": transcript or None,
            "transcript_source": "wechat" if transcript else None,
            "media": None,
            "finder_feed": finder_feed,
            **({"range_index": row.get("_range_index")} if time_ranges else {}),
        })
        if progress and idx % 2000 == 0:
            log(f"已处理 {idx}/{len(rows)} 条消息…")

    if self_username is None:
        log("发送者身份警告：未能确认本机账号 username，无法判断“我”；未使用昵称或数字 ID 猜测。")
    sender_warnings = {
        status: count for status, count in sender_counts.items()
        if status not in {"resolved", "system"}
    }
    if sender_warnings:
        reasons = {
            "missing_name2id": "来源分片缺少 Name2Id",
            "unsupported_name2id": "来源分片 Name2Id 结构不支持",
            "invalid_sender_id": "发送者 ID 无效",
            "unmapped_sender_id": "来源分片没有对应发送者 ID",
            "invalid_sender_username": "映射中的 username 无效",
            "unexpected_private_sender": "私聊映射到双方以外的账号",
            "self_unknown": "本机账号未确认",
        }
        summary = "；".join(
            f"{count}× {reasons.get(status, status)}"
            for status, count in sender_warnings.items()
        )
        log(
            f"发送者身份警告：{sum(sender_warnings.values())}/{len(parsed)} 条消息需复查；"
            f"{summary}。请查看 JSON 的 source_db、real_sender_id、sender_username、sender_status。"
        )

    media_stats = {
        "images_requested": 0, "images_exported": 0,
        "files_requested": 0, "files_exported": 0,
        "voices_requested": 0, "voices_exported": 0, "voices_decoded": 0,
        "voice_transcripts": 0,
        "voice_transcripts_native": 0,
        "voice_transcripts_local": 0,
        "voice_transcripts_cached": 0,
        "voice_transcripts_failed": 0,
        "videos_requested": 0, "videos_exported": 0,
    }

    if export_images or export_files or export_voices or export_videos:
        if "media_downloader" in cache:
            md = cache["media_downloader"]
        else:
            md = MediaDownloader(db)
            cache["media_downloader"] = md
        image_rows_exist = export_images and any(low_type(r.get("local_type")) == 3 for r in rows)
        file_rows_exist = export_files and any(
            low_type(r.get("local_type")) == 49 and parse_content(r.get("local_type"), r.get("message_content"), r.get("compress_content")).startswith("[文件]")
            for r in rows
        )
        video_rows_exist = export_videos and any(
            low_type(r.get("local_type")) in {43, 62}
            or _finder_feed_from_row(r) is not None
            for r in rows
        )
        image_index, image_keys, file_index, video_index = {}, None, {}, {}
        image_failures, file_failures, voice_failures, video_failures = Counter(), Counter(), Counter(), Counter()

        if image_rows_exist:
            log("正在定位本机图片缓存…")
            image_index = _index_image_files(db, username)
            if "cfg_probe" in cache:
                cfg_dword, cfg_error = cache["cfg_probe"]
                log("复用已探测的图片解密配置。")
            else:
                log("正在准备图片解密配置…")
                cfg_dword, cfg_error = _ensure_cfg_dword(db)
                cache["cfg_probe"] = (cfg_dword, cfg_error)
            if cfg_dword:
                try:
                    md._cfg_dword = cfg_dword
                except Exception:
                    pass
                log("已获取图片解密配置。")
            elif cfg_error:
                log(f"图片解密配置暂未获取：{cfg_error}")
            if image_index:
                if "image_keys" in cache:
                    image_keys = cache["image_keys"]
                    log("复用已探测的图片解密密钥。")
                else:
                    image_keys = _detect_image_keys_fast(md)
                    cache["image_keys"] = image_keys
                    log("图片解密密钥已就绪。" if image_keys else "未获取到图片解密密钥；将优先回退导出微信明文缩略图。")

        if file_rows_exist:
            if "file_index" in cache:
                file_index = cache["file_index"]
                log(f"复用已索引的本机文件缓存：{file_index.get('count', 0)} 个文件。")
            else:
                log("正在索引本机文件缓存…")
                file_index = _index_local_files(db)
                cache["file_index"] = file_index
                log(f"已索引本机文件缓存：{file_index.get('count', 0)} 个文件。")

        if video_rows_exist:
            log("正在索引本机视频缓存…")
            video_index = _index_video_files(db, username)
            log(f"已索引本机视频缓存：{video_index.get('count', 0)} 个 MP4。")

        if export_voices and _find_rust_silk() is None:
            log("未找到 rust-silk：语音仍会导出为 SILK，但暂不能自动生成 WAV。")

        asr_recognizer = None
        asr_cache_path = None
        asr_cache = {}
        asr_cache_dirty = False
        asr_failures = Counter()
        if transcribe_voices:
            ok, reason = local_asr_status()
            if not ok:
                raise RuntimeError(
                    reason
                    + "。请先安装本地语音识别模型后重新导出。"
                )
            if "asr_bundle" in cache:
                asr_recognizer, asr_cache_path, asr_cache = cache["asr_bundle"]
                log("复用已加载的 SenseVoice 本地语音识别模型。")
            else:
                log("正在加载 SenseVoice 本地语音识别模型（CPU，4 线程）…")
                asr_recognizer = _create_local_asr_recognizer()
                asr_cache_path, asr_cache = _load_asr_cache(Path(out_root))
                cache["asr_bundle"] = (
                    asr_recognizer,
                    asr_cache_path,
                    asr_cache,
                )
                log("本地语音识别已就绪。")

        image_dir = chat_dir / "media" / "images"
        file_dir = chat_dir / "media" / "files"
        voice_dir = chat_dir / "media" / "voices"
        video_dir = chat_dir / "media" / "videos"

        for idx, (row, msg) in enumerate(zip(rows, parsed), 1):
            t = low_type(row.get("local_type"))
            if export_images and t == 3:
                media_stats["images_requested"] += 1
                media, reason = _write_image_from_row(db, md, row, username, image_index, image_dir, image_keys)
                if media:
                    msg["media"] = _relativize_media(chat_dir, media)
                    media_stats["images_exported"] += 1
                else:
                    reason = reason or "未知原因"; image_failures[reason] += 1
                    msg["media"] = {"kind": "image", "available": False, "path": None, "reason": reason}

            elif export_files and t == 49 and msg["content"].startswith("[文件]"):
                media_stats["files_requested"] += 1
                media, reason = _copy_file_from_row(md, row, msg["content"], file_index, file_dir)
                if media:
                    msg["media"] = _relativize_media(chat_dir, media)
                    media_stats["files_exported"] += 1
                else:
                    reason = reason or "未知原因"; file_failures[reason] += 1
                    msg["media"] = {"kind": "file", "available": False, "path": None, "reason": reason}

            elif export_voices and t == 34:
                media_stats["voices_requested"] += 1
                media, reason, transcript = _write_voice_from_row(db, row, username, voice_dir)

                if transcript:
                    msg["transcript"] = transcript
                    msg["transcript_source"] = "wechat"
                    media_stats["voice_transcripts"] += 1
                    media_stats["voice_transcripts_native"] += 1

                if media:
                    media_stats["voices_exported"] += 1
                    if media.get("decoded"):
                        media_stats["voices_decoded"] += 1
                    elif reason:
                        voice_failures[reason] += 1

                    # 用户明确勾选后才运行本地 ASR。
                    if transcribe_voices and not msg.get("transcript"):
                        if media.get("decoded") and str(media.get("path") or "").lower().endswith(".wav"):
                            cache_key = media.get("voice_sha256") or ""
                            cached = asr_cache.get(cache_key) if cache_key else None
                            if cached:
                                msg["transcript"] = cached
                                msg["transcript_source"] = "local_asr"
                                media["transcript"] = cached
                                media["transcript_source"] = "local_asr"
                                media_stats["voice_transcripts"] += 1
                                media_stats["voice_transcripts_local"] += 1
                                media_stats["voice_transcripts_cached"] += 1
                            else:
                                asr_text, asr_reason = _transcribe_wav_local(
                                    asr_recognizer,
                                    Path(media["path"]),
                                )
                                if asr_text:
                                    msg["transcript"] = asr_text
                                    msg["transcript_source"] = "local_asr"
                                    media["transcript"] = asr_text
                                    media["transcript_source"] = "local_asr"
                                    media_stats["voice_transcripts"] += 1
                                    media_stats["voice_transcripts_local"] += 1
                                    if cache_key:
                                        asr_cache[cache_key] = asr_text
                                        asr_cache_dirty = True
                                else:
                                    media_stats["voice_transcripts_failed"] += 1
                                    asr_failures[asr_reason or "未知识别错误"] += 1
                        else:
                            media_stats["voice_transcripts_failed"] += 1
                            asr_failures["语音未成功转换为 WAV，无法进行本地识别"] += 1

                    msg["media"] = _relativize_media(chat_dir, media)
                else:
                    reason = reason or "未知原因"
                    voice_failures[reason] += 1
                    if transcribe_voices and not msg.get("transcript"):
                        media_stats["voice_transcripts_failed"] += 1
                        asr_failures["语音文件未成功导出"] += 1
                    msg["media"] = {
                        "kind": "voice",
                        "available": False,
                        "path": None,
                        "reason": reason,
                        "transcript": transcript,
                    }

            elif export_videos and (
                t in {43, 62} or msg.get("finder_feed")
            ):
                media_stats["videos_requested"] += 1
                media, reason = _write_video_from_row(
                    row,
                    video_index,
                    video_dir,
                    finder_feed=msg.get("finder_feed"),
                )
                if media:
                    msg["media"] = _relativize_media(chat_dir, media)
                    media_stats["videos_exported"] += 1
                else:
                    reason = reason or "未知原因"
                    video_failures[reason] += 1
                    msg["media"] = {
                        "kind": "video",
                        "available": False,
                        "path": None,
                        "reason": reason,
                        "source": (
                            "finder_feed"
                            if msg.get("finder_feed")
                            else "video_message"
                        ),
                    }

            if progress and idx % 200 == 0:
                log(
                    f"附件处理进度：{idx}/{len(rows)}，"
                    f"图片 {media_stats['images_exported']}/{media_stats['images_requested']}，"
                    f"文件 {media_stats['files_exported']}/{media_stats['files_requested']}，"
                    f"语音 {media_stats['voices_exported']}/{media_stats['voices_requested']}，"
                    f"视频 {media_stats['videos_exported']}/{media_stats['videos_requested']}"
                )

    if transcribe_voices and 'asr_cache_dirty' in locals() and asr_cache_dirty and asr_cache_path:
        _save_asr_cache(asr_cache_path, asr_cache)

    txt_path = chat_dir / "chat_full_for_llm.txt"
    md_path = chat_dir / "chat_full_for_llm.md"
    json_path = chat_dir / "chat_full_parsed.json"
    _write_txt(parsed, txt_path, is_group, target_name, time_ranges=time_ranges)
    _write_markdown(parsed, md_path, is_group, target_name, time_ranges=time_ranges)
    with json_path.open("w", encoding="utf-8-sig") as f:
        json.dump({
            "exporter_version": APP_VERSION,
            "chat_type": "group" if is_group else "private",
            "chat_name": target_name,
            "time_ranges": [r.to_dict() for r in time_ranges] or None,
            "message_count": len(parsed),
            "type_counts": type_counts,
            "sender_resolution_counts": dict(sender_counts),
            "media_stats": media_stats,
            "messages": parsed,
        }, f, ensure_ascii=False, indent=2)

    log(f"完成：{len(parsed)} 条消息")
    summaries = [
        (export_images, "图片", "images", image_failures if 'image_failures' in locals() else Counter()),
        (export_files, "文件", "files", file_failures if 'file_failures' in locals() else Counter()),
        (export_voices, "语音", "voices", voice_failures if 'voice_failures' in locals() else Counter()),
        (export_videos, "视频", "videos", video_failures if 'video_failures' in locals() else Counter()),
    ]
    for enabled, label, key, failures in summaries:
        if not enabled:
            continue
        requested = media_stats[f"{key}_requested"]
        exported = media_stats[f"{key}_exported"]
        log(f"{label}：{exported}/{requested} 已导出")
        if failures:
            summary = "；".join(f"{count}× {reason}" for reason, count in failures.most_common(3))
            log(f"{label}提示：{summary}")
    if export_voices:
        log(f"语音 WAV：{media_stats['voices_decoded']}/{media_stats['voices_exported']}")
    if transcribe_voices:
        log(
            f"语音转文字：{media_stats['voice_transcripts']}/{media_stats['voices_requested']}；"
            f"本地识别 {media_stats['voice_transcripts_local']}；"
            f"复用缓存 {media_stats['voice_transcripts_cached']}；"
            f"失败 {media_stats['voice_transcripts_failed']}"
        )
        if 'asr_failures' in locals() and asr_failures:
            summary = "；".join(
                f"{count}× {reason}"
                for reason, count in asr_failures.most_common(3)
            )
            log(f"语音转文字提示：{summary}")

    return {
        "chat_name": target_name,
        "is_group": is_group,
        "time_ranges": [r.to_dict() for r in time_ranges] or None,
        "message_count": len(parsed),
        "sender_resolution_counts": dict(sender_counts),
        "media_stats": media_stats,
        "output_dir": str(chat_dir.resolve()),
        "txt": str(txt_path.resolve()),
        "md": str(md_path.resolve()),
        "json": str(json_path.resolve()),
    }

# System/service identities that are not ordinary private/group chats.
_BATCH_SPECIAL_EXACT = frozenset({
    "filehelper", "fmessage", "floatbottle", "medianote", "newsapp",
    "weixin", "weixinreminder", "notifymessage", "qqmail", "tmessage",
    "qmessage", "mphelper", "weibo", "weixinloglevel",
    "brandservicesessionholder", "brandsessionholder",
})
_BATCH_SPECIAL_PREFIXES = ("gh_",)
_BATCH_MSG_TABLE_RE = re.compile(r"^Msg_([0-9a-fA-F]{32})$")


def _stable_batch_folder(username: str) -> str:
    """Folder identity depends only on stable username, never display order/name."""
    value = _identity_username(username)
    if value is None:
        raise ValueError("批量导出的会话 username 无效。")
    base = safe_folder_name(value)
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]
    stem = base[: max(1, 96 - len(digest))]
    return safe_folder_name(f"{stem} [{digest}]")


def _batch_message_hashes(db) -> set[str]:
    hashes = set()
    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name LIKE 'Msg_%'"
            )
            for row in rows:
                name = row[0]
                if not isinstance(name, str):
                    continue
                match = _BATCH_MSG_TABLE_RE.fullmatch(name)
                if match:
                    hashes.add(match.group(1).casefold())
        finally:
            conn.close()
    return hashes


def _batch_chat_candidates(db, progress=None):
    """Resolve actual local message tables to stable private/group usernames."""
    def log(message):
        if progress:
            progress(message)

    names = {}
    last_times = {}
    md5_to_username = {}

    try:
        nicks = db._nickname_index() or {}
    except Exception:
        nicks = {}

    def add_username(raw_username, display=None, last_time=None):
        username = _identity_username(raw_username)
        if username is None:
            return
        md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
        md5_to_username.setdefault(md5hex, username)
        if display:
            names.setdefault(username, str(display).strip())
        else:
            names.setdefault(username, nicks.get(username) or "")
        if last_time not in (None, ""):
            try:
                last_times[username] = int(last_time)
            except (TypeError, ValueError):
                pass

    for username, display in nicks.items():
        add_username(username, display)

    # Scan only the exact upstream contact/session tables, not arbitrary tables
    # containing a generic "username" column.
    for item in getattr(db, "_db_files", []) or []:
        if len(item) < 2:
            continue
        rel, path = item[0], item[1]
        basename = Path(str(path)).name.casefold()
        if basename not in {"contact.db", "session.db"}:
            continue
        try:
            conn = db._open(rel)
        except Exception:
            continue
        try:
            if basename == "contact.db":
                try:
                    rows = conn.execute(
                        "SELECT username, nick_name, remark FROM contact"
                    )
                    for username, nick_name, remark in rows:
                        add_username(
                            username,
                            remark or nick_name or nicks.get(username) or "",
                        )
                except Exception:
                    pass
            else:
                try:
                    rows = conn.execute(
                        "SELECT username, last_timestamp "
                        "FROM SessionTable WHERE is_hidden=0"
                    )
                    for username, last_timestamp in rows:
                        add_username(
                            username,
                            nicks.get(username) or "",
                            last_timestamp,
                        )
                except Exception:
                    pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    hashes = _batch_message_hashes(db)

    self_username = None
    try:
        self_username = _identity_username(
            (db.get_self_info() or {}).get("username")
        )
    except Exception:
        pass

    chats = []
    unresolved = 0
    for md5hex in hashes:
        username = md5_to_username.get(md5hex)
        if not username:
            unresolved += 1
            continue
        low = username.casefold()
        if username == self_username:
            continue
        if low in _BATCH_SPECIAL_EXACT or low.startswith(_BATCH_SPECIAL_PREFIXES):
            continue
        chats.append({
            "username": username,
            "name": names.get(username) or nicks.get(username) or username,
            "is_group": low.endswith("@chatroom"),
            "last_time": last_times.get(username),
        })

    def priority(item):
        value = item.get("last_time")
        known = value if isinstance(value, int) and value > 0 else 0
        return (
            0 if known else 1,
            -known,
            item["is_group"],
            item["name"].casefold(),
            item["username"],
        )

    chats.sort(key=priority)
    if unresolved:
        log(
            f"有 {unresolved} 个本地消息表无法从 contact/session 数据可靠反查 username，"
            "已跳过而不是猜测会话身份。"
        )
    return chats, unresolved


def _batch_time_text(value) -> str:
    if value in (None, ""):
        return ""
    return fmt_time(value)


def _write_all_chats_index(out_root: Path, chats: list[dict], meta: dict):
    out_root = Path(out_root)
    selected = meta.get("selection") == "selected"
    stem = "selected_chats_index" if selected else "all_chats_index"
    json_path = out_root / f"{stem}.json"
    md_path = out_root / f"{stem}.md"

    with json_path.open("w", encoding="utf-8-sig") as f:
        json.dump(
            {"exporter_version": APP_VERSION, **meta, "chats": chats},
            f,
            ensure_ascii=False,
            indent=2,
        )

    lines = [
        "# 选中聊天导出索引" if selected else "# 全部聊天导出索引",
        "",
        f"- 导出器版本：{APP_VERSION}",
        f"- 生成时间：{meta['generated_at']}",
        f"- 可可靠识别的本地会话：{meta['discovered_total']}",
        f"- 无法可靠反查身份的消息表：{meta['unresolved_message_tables']}",
        f"- 本次处理：{meta['selected_total']}",
        f"- 成功：{meta['exported']}；无消息：{meta['skipped_empty']}；失败：{meta['failed']}",
        f"- 消息总数：{meta['total_messages']}",
        "",
    ]
    if meta.get("limited"):
        lines.extend([
            f"- 本次使用 `--limit`，仅处理最近的 {meta['selected_total']} 个会话。",
            "",
        ])
    if meta.get("not_found"):
        lines.append(f"- 选中但无法导出的会话：{len(meta['not_found'])}")
        for item in meta["not_found"]:
            query = str(item.get("query") or "").replace("|", "\\|")
            lines.append(f"  - {query}：{item.get('reason') or '未找到'}")
        lines.append("")
    if meta.get("time_ranges"):
        labels = "；".join(item["label"] for item in meta["time_ranges"])
        lines.extend([
            f"- 导出时间段：{labels}；这些时间内没有消息的会话记为“无消息”。",
            "",
        ])
    lines.extend([
        "| 会话 | 类型 | 最近消息 | 消息数 | 状态 / 文件夹 |",
        "| --- | --- | --- | ---: | --- |",
    ])

    for item in chats:
        label = str(item.get("name") or item["username"]).replace("|", "\\|")
        if item["status"] == "exported":
            href = _markdown_href(item["folder"])
            status = f"[{item['folder']}]({href})"
        elif item["status"] == "skipped_empty":
            status = "无消息"
        else:
            error = str(item.get("error") or "未知错误").replace("|", "\\|")
            status = f"失败：{error}"
        lines.append(
            f"| {label} | {'群聊' if item['is_group'] else '私聊'} "
            f"| {item.get('last_time_text') or '—'} "
            f"| {item.get('message_count', 0)} | {status} |"
        )
    lines.append("")

    with md_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    return json_path, md_path


def _select_chats(db, chats, usernames, keywords, log):
    """从可识别会话中挑出选中的会话，保持选择顺序并去重。

    返回 (选中的会话, 无法导出的选择及原因)。不会为找不到的选择猜测身份。
    """
    by_username = {item["username"]: item for item in chats}
    picked = []
    seen = set()
    not_found = []

    def take(username, query):
        if username in seen:
            return
        if username not in by_username:
            not_found.append({
                "query": query,
                "reason": "本机没有该会话的本地消息，或无法可靠识别身份",
            })
            return
        seen.add(username)
        picked.append(by_username[username])

    for raw in usernames:
        username = _identity_username(raw)
        if username is None:
            not_found.append({"query": str(raw), "reason": "username 无效"})
            continue
        take(username, username)

    chat_hashes = _batch_message_hashes(db) if keywords else None
    for keyword in keywords:
        keyword = str(keyword or "").strip()
        if not keyword:
            continue
        try:
            target = find_contact(db, keyword, chat_hashes=chat_hashes)
        except ValueError as exc:
            not_found.append({"query": keyword, "reason": str(exc)})
            continue
        username = _identity_username(target.get("username"))
        if username is None:
            not_found.append({"query": keyword, "reason": "匹配到的联系人 username 无效"})
            continue
        shown = target.get("remark") or target.get("nick_name") or username
        if shown != keyword:
            log(f"“{keyword}”匹配到：{shown}")
        take(username, keyword)

    for item in not_found:
        log(f"选中的会话无法导出：{item['query']}（{item['reason']}）")
    return picked, not_found


def list_chats(db_dir=None, progress=None):
    """列出本机可可靠识别、可导出的私聊和群聊（供 GUI 多选）。

    与批量导出使用同一套识别规则；同样在一次性敏感工作目录中运行，结束后清理。
    返回 {"chats": [...], "unresolved_message_tables": n}，会话按最近消息时间排序。
    """
    def log(message):
        if progress:
            progress(message)

    stale_report = clear_current_sensitive_cache()
    if stale_report.get("removed"):
        log(f"已自动清理 {len(stale_report['removed'])} 个上次异常退出留下的敏感临时目录。")

    workdir = _create_sensitive_workdir()
    log("敏感数据库密钥和解密缓存将使用一次性临时目录，读取结束后自动清理。")
    try:
        with _upstream_sensitive_sandbox(workdir):
            resolved = resolve_db_dir(db_dir) if db_dir else None
            log("正在读取本机聊天列表…")
            db = WeChatDB(db_dir=resolved, workdir=str(workdir))
            chats, unresolved = _batch_chat_candidates(db, progress=progress)
    except BaseException:
        _cleanup_sensitive_workdir(workdir, progress=progress)
        raise
    cleanup_ok, cleanup_error = _cleanup_sensitive_workdir(workdir, progress=progress)

    items = [
        {
            "username": item["username"],
            "name": item["name"],
            "is_group": bool(item["is_group"]),
            "last_time": item.get("last_time"),
            "last_time_text": _batch_time_text(item.get("last_time")),
        }
        for item in chats
    ]
    log(f"共找到 {len(items)} 个可导出的会话。")
    return {
        "chats": items,
        "unresolved_message_tables": unresolved,
        "sensitive_cache_cleanup": cleanup_ok,
        "sensitive_cache_cleanup_error": cleanup_error,
    }


def _export_all_chats_impl(
    out_root="exports",
    progress=None,
    export_images=False,
    export_files=False,
    export_voices=False,
    export_videos=False,
    transcribe_voices=False,
    db_dir=None,
    workdir=None,
    limit=None,
    time_ranges=None,
    usernames=None,
    keywords=None,
):
    """usernames / keywords 为 None 时导出全部；否则只导出选中的会话。

    usernames 来自 list_chats() 的稳定 username（GUI 多选）；keywords 是备注、
    昵称或群名（命令行），按单会话导出相同的规则解析。两者可同时使用。
    """
    def log(message):
        if progress:
            progress(message)

    if transcribe_voices:
        export_voices = True
    time_ranges = list(time_ranges or [])
    selecting = usernames is not None or keywords is not None

    if db_dir:
        db_dir = resolve_db_dir(db_dir)
        log(f"正在连接微信本地数据库…（指定目录：{db_dir}）")
    else:
        log("正在连接微信本地数据库…")

    db = WeChatDB(db_dir=db_dir, workdir=str(workdir) if workdir else None)
    log("正在枚举本机实际存在消息记录的私聊和群聊…")
    chats, unresolved = _batch_chat_candidates(db, progress=progress)
    if not chats:
        extra = (
            f"；另有 {unresolved} 个消息表无法可靠反查会话身份"
            if unresolved
            else ""
        )
        raise ValueError(
            "没有发现可可靠识别并导出的本地私聊或群聊" + extra + "。"
        )

    discovered_total = len(chats)
    not_found = []
    if selecting:
        chats, not_found = _select_chats(
            db, chats, usernames or [], keywords or [], log
        )
        if not chats:
            details = "；".join(
                f"{item['query']}（{item['reason']}）" for item in not_found
            )
            raise ValueError("选中的会话都无法导出：" + (details or "没有选择任何会话"))
    pool_total = len(chats)
    if limit is not None:
        chats = chats[:limit]
    limited = len(chats) < pool_total

    if selecting:
        log(f"本次导出选中的 {len(chats)} 个会话。")
    elif limited:
        log(f"已按数量上限只处理最近的 {len(chats)} 个会话。")
    else:
        log(f"共发现 {discovered_total} 个可可靠识别的本地会话。")

    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    index_cache = {}
    results = []
    exported = skipped_empty = failed = total_messages = 0

    for position, contact in enumerate(chats, 1):
        name = contact.get("name") or contact["username"]
        folder = _stable_batch_folder(contact["username"])
        entry = {
            "name": name,
            "username": contact["username"],
            "is_group": bool(contact["is_group"]),
            "last_time": contact.get("last_time"),
            "last_time_text": _batch_time_text(contact.get("last_time")),
            "folder": folder,
            "status": "failed",
            "message_count": 0,
            "output_dir": None,
            "txt": None,
            "md": None,
            "json": None,
            "media_stats": None,
            "sender_resolution_counts": None,
            "error": None,
        }
        kind = "群聊" if entry["is_group"] else "私聊"
        log(f"[{position}/{len(chats)}] {kind}：{name}")

        try:
            result = _export_chat_impl(
                out_root=out_root,
                progress=progress,
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db=db,
                contact=contact,
                folder_name=folder,
                index_cache=index_cache,
                time_ranges=time_ranges,
            )
        except EmptyConversationError as exc:
            entry["status"] = "skipped_empty"
            entry["error"] = str(exc)
            skipped_empty += 1
            if time_ranges:
                log(f"该会话在所选时间段内没有消息，已跳过：{name}")
            else:
                log(f"该会话没有可读取的本地消息，已跳过：{name}")
        except Exception as exc:
            entry["status"] = "failed"
            entry["error"] = f"{type(exc).__name__}: {exc}"
            failed += 1
            log(f"该会话导出失败，继续下一个：{entry['error']}")
        else:
            entry.update({
                "status": "exported",
                "message_count": result["message_count"],
                "output_dir": result["output_dir"],
                "txt": result["txt"],
                "md": result["md"],
                "json": result["json"],
                "media_stats": result["media_stats"],
                "sender_resolution_counts": result["sender_resolution_counts"],
            })
            exported += 1
            total_messages += result["message_count"]

        results.append(entry)

    meta = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "discovered_total": discovered_total,
        "unresolved_message_tables": unresolved,
        "selected_total": len(chats),
        "limited": limited,
        "selection": "selected" if selecting else "all",
        "not_found": not_found,
        "time_ranges": [r.to_dict() for r in time_ranges] or None,
        "exported": exported,
        "skipped_empty": skipped_empty,
        "failed": failed,
        "total_messages": total_messages,
        "export_images": bool(export_images),
        "export_files": bool(export_files),
        "export_voices": bool(export_voices),
        "export_videos": bool(export_videos),
        "transcribe_voices": bool(transcribe_voices),
    }
    index_json, index_md = _write_all_chats_index(out_root, results, meta)
    log(
        f"全部完成：成功 {exported}、无消息 {skipped_empty}、失败 {failed}；"
        f"共 {total_messages} 条消息。"
    )
    if not_found:
        log(f"另有 {len(not_found)} 个选中的会话无法导出，原因见总索引。")
    log(f"总索引：{index_md}")

    return {
        **meta,
        "output_dir": str(out_root.resolve()),
        "index_json": str(index_json.resolve()),
        "index_md": str(index_md.resolve()),
        "chats": results,
    }


def export_all_chats(
    out_root="exports",
    progress=None,
    export_images=False,
    export_files=False,
    export_voices=False,
    export_videos=False,
    transcribe_voices=False,
    db_dir=None,
    limit=None,
    time_ranges=None,
    usernames=None,
    keywords=None,
):
    """Export all reliably identified local private/group conversations.

    传入 usernames 和/或 keywords 时只导出选中的会话（多选导出），
    输出结构与批量导出相同，总索引为 selected_chats_index.md / .json。

    time_ranges: 可选时间段（多行文本、字符串列表或 TimeRange 列表，写法见
    time_ranges.py），只导出落在任一时间段内的消息和附件。
    """
    time_ranges = parse_time_ranges(time_ranges)
    if usernames is not None:
        usernames = [u for u in usernames if str(u or "").strip()]
    if keywords is not None:
        keywords = [k for k in keywords if str(k or "").strip()]
    if usernames is not None or keywords is not None:
        if not (usernames or keywords):
            raise ValueError("请至少选择一个要导出的会话。")
    if limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise ValueError("会话数量上限（limit）必须是正整数。")
        if limit <= 0:
            raise ValueError("会话数量上限（limit）必须是正整数。")

    stale_report = clear_current_sensitive_cache()
    if progress and stale_report.get("removed"):
        progress(
            f"已自动清理 {len(stale_report['removed'])} 个上次异常退出留下的敏感临时目录。"
        )

    workdir = _create_sensitive_workdir()
    if progress:
        progress("敏感数据库密钥和解密缓存将使用一次性临时目录，导出结束后自动清理。")

    result = None
    try:
        with _upstream_sensitive_sandbox(workdir):
            result = _export_all_chats_impl(
                out_root=out_root,
                progress=progress,
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db_dir=db_dir,
                workdir=str(workdir),
                limit=limit,
                time_ranges=time_ranges,
                usernames=usernames,
                keywords=keywords,
            )
    except BaseException:
        _cleanup_sensitive_workdir(workdir, progress=progress)
        raise

    cleanup_ok, cleanup_error = _cleanup_sensitive_workdir(
        workdir,
        progress=progress,
    )
    result["sensitive_cache_cleanup"] = cleanup_ok
    result["sensitive_cache_cleanup_error"] = cleanup_error
    return result


def export_selected_chats(usernames=None, keywords=None, out_root="exports", **kwargs):
    """多选导出：只导出 usernames（稳定 username）和/或 keywords（备注/昵称/群名）。"""
    return export_all_chats(
        out_root,
        usernames=list(usernames or []),
        keywords=list(keywords or []),
        **kwargs,
    )


def export_chat(
    keyword: str,
    out_root="exports",
    progress=None,
    export_images=False,
    export_files=False,
    export_voices=False,
    export_videos=False,
    transcribe_voices=False,
    db_dir=None,
    time_ranges=None,
):
    # time_ranges: 可选时间段（写法见 time_ranges.py），只导出落在任一时间段内的
    # 消息和附件。先校验格式，避免连接数据库后才报错。
    time_ranges = parse_time_ranges(time_ranges)

    # 导出前顺便清理本项目上次异常退出留下、且已确认失效的工作目录。
    stale_report = clear_current_sensitive_cache()
    if progress and stale_report.get("removed"):
        progress(
            f"已自动清理 {len(stale_report['removed'])} 个上次异常退出留下的敏感临时目录。"
        )

    # 在一次性临时 workdir 中完成导出，并在结束后清理敏感缓存。
    workdir = _create_sensitive_workdir()
    if progress:
        progress("敏感数据库密钥和解密缓存将使用一次性临时目录，导出结束后自动清理。")

    result = None
    try:
        # Enter before WeChatDB construction: upstream may write durable keys
        # or switch account workdirs during __init__.
        with _upstream_sensitive_sandbox(workdir):
            result = _export_chat_impl(
                keyword,
                out_root=out_root,
                progress=progress,
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db_dir=db_dir,
                workdir=str(workdir),
                time_ranges=time_ranges,
            )
    except BaseException:
        # KeyboardInterrupt / SystemExit 也先尽力删除本次敏感工作目录，再原样抛出。
        _cleanup_sensitive_workdir(workdir, progress=progress)
        raise

    cleanup_ok, cleanup_error = _cleanup_sensitive_workdir(
        workdir,
        progress=progress,
    )
    result["sensitive_cache_cleanup"] = cleanup_ok
    result["sensitive_cache_cleanup_error"] = cleanup_error
    return result
