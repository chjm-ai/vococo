"""普通文档参数与命令。图片、视频只引用宿主准备好的固定文件名。"""
from __future__ import annotations

import re
from html import escape
from urllib.parse import urlsplit

_FETCH = {"doc", "detail", "scope", "keyword", "start_block_id", "end_block_id", "max_depth",
          "context_before", "context_after"}
_SEARCH = {"query", "page_size", "page_token"}
_WRITE = {"title", "content", "parent_token", "mode", "pattern", "revision_id", "block_id"}
_BLOCK_RANGE = {"start_block_id", "end_block_id"}
_IMAGE = {"doc", "image_path", "block_id", "caption", "width", "height", "revision_id"}
_VIDEO = {"doc", "video_path", "block_id", "title", "revision_id"}
OPERATIONS = {
    "fetch": (_FETCH, "read"), "search": (_SEARCH, "read"),
    "create": ({"title", "content", "parent_token"}, "write"),
    "update": ({"doc", "content", "mode", "pattern", "revision_id", "block_id"} | _BLOCK_RANGE, "write"),
    "insert_image": (_IMAGE, "write"), "insert_video": (_VIDEO, "write"),
}


def document_ref(value: str) -> str:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9]+", value):
        return value
    if not isinstance(value, str):
        raise ValueError("文档标识必须是 token 或飞书 HTTPS 文档链接")
    url = urlsplit(value)
    host = url.hostname or ""
    trusted = any(host == domain or host.endswith("." + domain) for domain in ("feishu.cn", "larksuite.com"))
    if (url.scheme != "https" or not trusted or url.username or url.password or url.port
            or not re.fullmatch(r"/(docx|wiki)/[A-Za-z0-9]+/?", url.path)):
        raise ValueError("只接受飞书 HTTPS 文档链接或字母数字 token")
    return f"https://{host}{url.path}"


def _text(args: dict, key: str, *, required=False) -> str:
    value = args.get(key, "")
    if not isinstance(value, str) or "\0" in value or len(value) > 200_000:
        raise ValueError(f"{key} 必须是长度不超过20万的文本")
    if required and not value.strip():
        raise ValueError(f"缺少 {key}")
    return value


def _choice(args: dict, key: str, choices: tuple, default: str) -> str:
    value = args.get(key, default)
    if value not in choices:
        raise ValueError(f"{key} 只支持 {' / '.join(choices)}")
    return value


def _fetch(args: dict) -> tuple[list[str], str]:
    argv = ["docs", "+fetch", "--doc", document_ref(args.get("doc")), "--as", "user"]
    argv += ["--detail", _choice(args, "detail", ("simple", "with-ids", "full"), "simple")]
    scope = _choice(args, "scope", ("all", "outline", "keyword", "section", "range"), "all")
    if scope != "all":
        argv += ["--scope", scope]
    for key in ("keyword", "start_block_id", "end_block_id"):
        if key in args:
            argv += ["--" + key.replace("_", "-"), _text(args, key, required=True)]
    if scope == "keyword" and not args.get("keyword"):
        raise ValueError("keyword 范围需要 keyword")
    if scope in ("section", "range") and not args.get("start_block_id"):
        raise ValueError("章节或区间需要 start_block_id")
    depth = args.get("max_depth", -1)
    if type(depth) is not int or not -1 <= depth <= 20:
        raise ValueError("max_depth 必须是 -1 至20的整数")
    for key in ("context_before", "context_after"):
        if key in args:
            value = args[key]
            if scope not in {"section", "range", "keyword"} or type(value) is not int or not 0 <= value <= 20:
                raise ValueError(f"{key} 仅用于 section、range、keyword 范围，必须是 0 至20的整数。")
            argv += ["--" + key.replace("_", "-"), str(value)]
    return argv + ["--max-depth", str(depth)], ""


def _search(args: dict) -> tuple[list[str], str]:
    query = _text(args, "query", required=True).strip()
    page_size = args.get("page_size", 15)
    if len(query) > 500 or any(ord(ch) < 32 for ch in query):
        raise ValueError("query 必须是 500 字内的单行关键词，不能包含凭据")
    if type(page_size) is not int or not 1 <= page_size <= 20:
        raise ValueError("page_size 必须是 1 至 20 的整数")
    argv = ["docs", "+search", "--as", "user", "--query=" + query, "--page-size", str(page_size)]
    if "page_token" in args:
        page_token = _text(args, "page_token", required=True)
        if len(page_token) > 4096 or any(ch.isspace() or ord(ch) < 32 for ch in page_token):
            raise ValueError("page_token 必须是飞书返回的分页标识")
        argv.append("--page-token=" + page_token)
    return argv, ""


def _block_id(args: dict) -> str:
    value = _text(args, "block_id", required=True)
    if not re.fullmatch(r"[A-Za-z0-9]+|0|-1", value):
        raise ValueError("block_id 必须是单个块标识、0（开头）或 -1（末尾）")
    return value


def _revision(args: dict) -> list[str]:
    revision = args.get("revision_id", -1)
    if type(revision) is not int or revision < -1:
        raise ValueError("revision_id 必须是 -1 或非负整数")
    return ["--revision-id", str(revision)]


def _media(args: dict, video: bool) -> tuple[list[str], str]:
    if video:
        _text(args, "video_path", required=True)
        title = _text(args, "title").strip() or "视频"
        if len(title) > 100 or any(ord(ch) < 32 for ch in title):
            raise ValueError("视频标题必须是100字内的单行文本，不能包含凭据。")
        name = title if title.lower().endswith(".mp4") else title + ".mp4"
        content = f'<figure view-type="Preview"><source path="@./video.mp4" name="{escape(name, quote=True)}"/></figure>'
    else:
        _text(args, "image_path", required=True)
        attributes = {'path': '@./image.png', 'caption': _text(args, "caption")}
        for key in ("width", "height"):
            if key in args:
                if type(args[key]) is not int or not 1 <= args[key] <= 10000:
                    raise ValueError(f"{key} 必须是1至10000的整数")
                attributes[key] = str(args[key])
        content = '<img ' + ' '.join(f'{key}="{escape(value, quote=True)}"' for key, value in attributes.items()) + '/>'
    argv = ["docs", "+update", "--as", "user", "--doc", document_ref(args.get("doc")),
            "--command", "block_insert_after", "--block-id", _block_id(args),
            "--doc-format", "xml", "--content", "-"]
    return argv + _revision(args), content


def _markdown(args: dict, *, allow_empty: bool = False) -> str:
    if "content" not in args:
        raise ValueError("缺少 content；删除匹配文字时请显式传空字符串")
    content = _text(args, "content", required=not allow_empty)
    if content.startswith("@") or re.search(r"<\s*[/!?]?[A-Za-z]|!\s*\[", content):
        raise ValueError("只接受纯 Markdown 文本，不接受 XML/HTML、图片或附件资源；不能上传宿主文件")
    return content


def _block_patch(args: dict, mode: str) -> tuple[list[str], str]:
    doc = document_ref(args.get("doc"))
    keys = args.keys() & (_BLOCK_RANGE | {"block_id"})
    if keys != {"block_id"} and keys != _BLOCK_RANGE:
        raise ValueError("请指定一个 block_id，或成对指定同父连续范围的 start_block_id 和 end_block_id。")
    base = urlsplit(doc).path.rstrip("/").split("/")[-1]
    targets = []
    for key in sorted(keys):
        value = _text(args, key, required=True)
        if not re.fullmatch(r"[A-Za-z0-9]{1,128}", value) or value in {"0", base}:
            raise ValueError(f"{key} 必须是最新读取返回的真实块 ID，不接受文档根、0 或 -1。")
        targets.extend(["--" + key.replace("_", "-"), value])
    revision = args.get("revision_id")
    if type(revision) is not int or revision <= 0:
        raise ValueError("局部删除或替换必须指定最新读取返回的正整数 revision_id。")
    argv = ["docs", "+update", "--as", "user", "--doc", doc, "--command", mode, *targets, *_revision(args)]
    if mode == "block_delete":
        if "content" in args:
            raise ValueError("block_delete 不接受 content；只按块 ID 删除。")
        return argv, ""
    return argv + ["--doc-format", "markdown", "--content", "-"], _markdown(args)


def _write(args: dict, operation: str) -> tuple[list[str], str]:
    mode = args.get("mode", "append")
    if operation == "update" and mode in ("block_replace", "block_delete"):
        if "pattern" in args:
            raise ValueError("局部块编辑不接受 pattern。")
        return _block_patch(args, mode)
    if args.keys() & _BLOCK_RANGE:
        raise ValueError("start_block_id 和 end_block_id 仅用于局部块编辑。")
    content = _markdown(args, allow_empty=operation == "update" and mode == "str_replace")
    argv = ["docs", "+" + operation, "--as", "user", "--doc-format", "markdown", "--content", "-"]
    if operation == "create":
        if "title" in args:
            argv += ["--title", _text(args, "title", required=True)]
        if "parent_token" in args:
            argv += ["--parent-token", document_ref(args["parent_token"])]
        return argv, content
    mode = _choice(args, "mode", ("append", "str_replace", "overwrite", "block_insert_after"), "append")
    argv += ["--doc", document_ref(args.get("doc")), "--command", mode]
    if mode == "str_replace":
        argv += ["--pattern", _text(args, "pattern", required=True)]
    if mode == "block_insert_after":
        argv += ["--block-id", _block_id(args)]
    elif "block_id" in args:
        raise ValueError("block_id 仅用于 block_insert_after")
    return argv + _revision(args), content


def command_for(args: dict) -> tuple[list[str], str]:
    operation = _choice(args, "operation", tuple(OPERATIONS), "fetch")
    if set(args) - OPERATIONS[operation][0] - {"operation"}:
        raise ValueError("包含不支持的参数；不能传入命令、文件或任意 CLI 参数")
    if operation in {"insert_image", "insert_video"}:
        return _media(args, operation == "insert_video")
    if operation == "search":
        return _search(args)
    return _fetch(args) if operation == "fetch" else _write(args, operation)
