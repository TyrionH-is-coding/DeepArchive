"""第三方公开目录，仅接受配置学科、出版社和明确的整册 PDF 链接。"""

import re
from urllib.parse import unquote, urljoin, urlsplit

from . import archive, sources
from .adoption import MAIN
from .fetch import Response, allowed
from .priority_jobs import key_high
from .storage import ConfigurationError, atomic, digest, parse
from .verify import norm


def entries(document, policy):
    """读取实际链接全名。目录列表有时将可见文件名截短。"""
    base = policy["url"]
    prefix = unquote(urlsplit(base).path)
    course = policy["course"]
    series = policy["series_label"]
    if (
        course not in MAIN
        or not prefix.endswith("/" + course + "/" + series + "/")
        or not allowed(base, policy)
        or urlsplit(base).scheme != "https"
    ):
        raise ConfigurationError("目录范围与学科或版本不符")
    soup = sources.soup_of(document)
    if not soup.h1 or norm(soup.h1.get_text()) != norm("目录:" + prefix):
        raise ConfigurationError("未识别该学科公开文件目录")
    found = {}
    for a in soup.select("a[href]"):
        link = a["href"]
        if any(c in link for c in "\\\r\n\0") or ".." in unquote(link).split("/"):
            continue
        url = urljoin(base, link)
        target = urlsplit(url)
        path = unquote(target.path)
        if (
            target.scheme != "https"
            or target.query
            or target.fragment
            or target.netloc != urlsplit(base).netloc
            or path.rpartition("/")[0] + "/" != prefix
            or not allowed(url, policy)
        ):
            continue
        name = path.rsplit("/", 1)[1]
        if not re.fullmatch(
            r"普通高中教科书[·• ]?"
            + re.escape(course)
            + r"(?:选择性)?必修\s*第[一二三四五六七八九十1-9]册\.pdf",
            name,
            re.I,
        ):
            continue
        title = name[:-4]
        k = key_high(
            dict(title=title, subject=course, publisher=policy["book_publisher"], series=series)
        )
        if not k[2] or (k in found and found[k]["url"] != url):
            raise ConfigurationError("同一模块的文件入口有歧义")
        found[k] = dict(url=url, title=title, filename=name)
    if not found:
        raise ConfigurationError("公开目录无独立教材链接")
    return found


def checked(v, path, url):
    meta_path = path.with_suffix(".resume")
    if (
        not path.resolve().is_relative_to(v.home)
        or not path.is_file()
        or path.is_symlink()
        or not meta_path.resolve().is_relative_to(v.home)
        or not meta_path.is_file()
        or meta_path.is_symlink()
        or meta_path.stat().st_size > 65536
    ):
        raise ConfigurationError("缺少库内下载文件")
    try:
        meta = parse(meta_path.read_text("utf8"))
    except (ValueError, RecursionError) as exc:
        raise ConfigurationError("下载凭据无效") from exc
    if (
        not isinstance(meta, dict)
        or not isinstance(meta.get("headers"), dict)
        or meta.get("url") != url
        or path.stat().st_size != meta.get("size")
        or meta.get("size", 0) <= 0
        or meta.get("expected") not in (None, meta["size"])
        or digest(path) != meta.get("hash")
    ):
        raise ConfigurationError("下载 URL、长度或摘要不符")
    return meta


def accept(v, sid, listing, path, term):
    """不把目录来源声称为官方原件。清单、书目及独立文件按实际下载网址关联。"""
    from .priority_match import goals

    p = sources.policy_for(v, sid)
    if (
        p.get("adapter") != "open_directory"
        or p.get("access") != "direct_file"
        or not p.get("https_only")
    ):
        raise ConfigurationError("缺少公开下载范围")
    index = checked(v, listing, p["url"])
    if index["size"] > 2 * 1024**2:
        raise ConfigurationError("目录异常增大")
    body = listing.read_bytes()
    rows = entries(body, p)
    url = parse(path.with_suffix(".resume").read_text("utf8")).get("url")
    match = [k for k, x in rows.items() if x["url"] == url]
    if len(match) != 1 or len(goals(v, term).get(match[0], [])) != 1:
        raise ConfigurationError("目录和当季书目未能唯一对应")
    row = rows[match[0]]
    meta = checked(v, path, url)
    if not meta.get("expected") or archive.inspect_file(path, "pdf")[0] != "pdf":
        raise ConfigurationError("文件长度不明确或并非独立 PDF")
    sha = meta["hash"]
    if v.scalar("SELECT 1 FROM priority_retired WHERE hash=?", (sha,)):
        raise ConfigurationError("此文件已按旧版退役")
    dest = v.file("snapshots/community/" + index["hash"] + ".data")
    if not dest.exists():
        atomic(dest, body)
    if digest(dest) != index["hash"]:
        raise ConfigurationError("目录摘要不符")
    response = Response("saved", p["url"], dest, index["hash"], index["size"], headers=index["headers"])
    snap, _ = sources.snapshot(v, p, p["url"], response, p["title"], dict(entries=len(rows)))
    detail = dict(
        via="open_directory",
        stage="高中",
        subject=p["course"],
        book_publisher=p["book_publisher"],
        series_label=p["series_label"],
        expected_hash=sha,
        filename=row["filename"],
        use_scope=p["use_scope"],
        directory_snapshot=snap,
        term_basis="按当期书目比对，目录时间仅为发布线索",
    )
    cid = sources.candidate(
        v,
        sid,
        url,
        row["title"],
        "student",
        "full",
        term,
        snap=snap,
        page=p["url"],
        access="public_download",
        detail=detail,
    )
    if not v.scalar("SELECT 1 FROM acquisition WHERE candidate_id=? AND hash=?", (cid, sha)):
        archive.stage_copy(v, path, cid, expected=sha)
    return cid, sha
