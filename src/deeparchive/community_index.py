"""公开社区目录。只解释 Git 树与书目清单，不运行仓库代码或接受清单中的下载地址。"""

import hashlib
import json
import re
from collections import defaultdict
from urllib.parse import parse_qs, quote, urlsplit

from .catalog import pubname
from .sources import classify, role_for

NEW = "GH-NEW"
TAP = "GH-TAP"
HIGH = "GH-HIGH"
SHANGHAI = "GH-SH"
UNIFIED = "GH-WB"
REPOS = {
    NEW: ("NBrangerF/China-Textbook-New", "main"),
    TAP: ("TapXWorld/ChinaTextbook", "master"),
    UNIFIED: ("13888285815/workbuddy-ChinaTextbook2026", "main"),
    SHANGHAI: ("langningchen/shanghai-textbook-data", "main"),
    HIGH: ("CodeByJLH/CN-PEP-Textbooks-Senior", "main"),
}
STAGES = {"小学", "初中", "高中", "小学（五•四学制）", "初中（五•四学制）"}
USE = "仅在本机个人学习，按书内声明及原权利人要求使用。不得商用、转发或上传"
OID = re.compile("[a-f0-9]{40}")
HASH = re.compile("[a-f0-9]{64}")
MEDIA = re.compile("音乐|歌曲|伴奏|乐谱|唱游|歌唱|器乐|歌谱|合唱|配套音响|简谱|五线谱|曲谱|歌集")
GROUPS = {("初中", "数学"), ("初中", "化学"), ("高中", "英语"), ("高中", "化学"), ("高中", "地理")}
PRIORITY = {
    "语文",
    "数学",
    "英语",
    "历史",
    "化学",
    "物理",
    "生物学",
    "地理",
    "科学",
    "道德与法治",
    "思想政治",
}


class CatalogError(ValueError):
    pass


def checked_json(data, *, expected=dict):
    def unique(items):
        result = dict(items)
        if len(result) != len(items):
            raise CatalogError("JSON 字段重复")
        return result

    try:
        result = json.loads(data, object_pairs_hook=unique)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise CatalogError("目录不是有效 JSON") from exc
    if not isinstance(result, expected):
        raise CatalogError("目录顶层类型变化")
    return result


def path_ok(name):
    return (
        isinstance(name, str)
        and 0 < len(name) <= 1024
        and not re.search(r"[\x00-\x1f\x7f\\%?#\u202a-\u202e\u2066-\u2069]", name)
        and all(part not in ("", ".", "..") for part in name.split("/"))
    )


def revision(value):
    if not isinstance(value, str) or not OID.fullmatch(value):
        raise CatalogError("Git 提交标识无效")
    return value


def source_url(sid, commit, name="", *, raw=False):
    repo = REPOS[sid][0]
    revision(commit)
    if name and not path_ok(name):
        raise CatalogError("Git 路径无效")
    if raw:
        return f"https://raw.githubusercontent.com/{repo}/{commit}/" + quote(name)
    mode = "blob" if name else "tree"
    return f"https://github.com/{repo}/{mode}/{commit}" + ("/" + quote(name) if name else "")


def check_tree(data, commit):
    doc = checked_json(data)
    if (
        revision(doc.get("sha")) != revision(commit)
        or doc.get("truncated") is not False
        or not isinstance(doc.get("tree"), list)
        or not doc["tree"]
    ):
        raise CatalogError("提交不一致、空树或 Git 树被截断")
    files = {}
    for row in doc["tree"]:
        if not isinstance(row, dict) or not path_ok(row.get("path")):
            raise CatalogError("目录节点路径异常")
        if row.get("mode") != "100644" or row.get("type") != "blob":
            continue
        name = row["path"]
        if name in files or type(row.get("size")) is not int or row["size"] < 0:
            raise CatalogError("重复路径或 Git 文件长度无效")
        files[name] = dict(path=name, sha=revision(row.get("sha")), size=row["size"])
    return files


def git_hasher(length):
    """按 Git 存储格式复核单个对象。馆藏身份始终由完整文件的 SHA-256 决定。"""
    return hashlib.sha1(f"blob {length}\0".encode("ascii"), usedforsecurity=False)


def verify_stream(path, parts):
    """同时验本地原件和对应的一组连续分片，不用路径或相同尺寸代替字节验证。"""
    if not path.is_file() or path.stat().st_size != sum(x["size"] for x in parts):
        return None
    full = hashlib.sha256()
    if len(parts) == 1 and parts[0].get("lfs"):
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024**2), b""):
                full.update(chunk)
        return full.hexdigest() if full.hexdigest() == parts[0]["lfs"] else None
    with path.open("rb") as f:
        for part in parts:
            n = part["size"]
            h = git_hasher(n)
            while n:
                buf = f.read(min(n, 1024**2))
                if not buf:
                    return None
                h.update(buf)
                full.update(buf)
                n -= len(buf)
            if h.hexdigest() != part["sha"]:
                return None
        if f.read(1):
            return None
    return full.hexdigest()


def publisher(label):
    if "-" in label:
        agency = label.split("-", 1)[1].strip()
        if re.search("出版社|书店|书局|出版公司|出版集团|出版有限|地图学社", agency):
            return agency
    short = re.split(r"[（( ]", label)[0]
    if short.startswith("配套"):
        return None
    for option in (short, short.removesuffix("版")):
        canonical = pubname(option)
        if canonical and canonical != option and "出版社" in canonical:
            return canonical
    return None


def platform_ref(book):
    try:
        url = urlsplit(str(book.get("platform_url") or ""))
        if (url.scheme, url.netloc, url.path) == ("https", "basic.smartedu.cn", "/tchMaterial/detail"):
            ids = parse_qs(url.query).get("contentId", [])
            if len(ids) == 1 and re.fullmatch(r"[a-fA-F0-9-]{32,36}", ids[0]):
                return ids[0]
    except ValueError:
        pass
    return None


def entry(sid, commit, path, parts, book=None):
    book = book or {}
    segment, subject, label, *_, filename = path.split("/")
    stage = segment.split("（")[0]
    label = book.get("edition") or label
    title = filename[:-4]
    agency = publisher(label)
    music = bool(
        MEDIA.search(path)
        or (subject == "艺术" and not re.search("美术创意实践|影视与数字媒体艺术实践", title))
    )
    kind = classify(title, "atlas" if "图册" in subject else "student")
    role = role_for(title, kind)
    if subject.endswith("书法练习指导") and kind == "student":
        kind, role = "exercise", "companion"
    focus = (
        (stage, subject) in GROUPS
        and agency == "人民教育出版社"
        and "五四" not in label
        and "五•四" not in segment
        and kind == "student"
    )
    detail = dict(
        via="community",
        repository=REPOS[sid][0],
        commit=commit,
        git_path=path,
        parts=parts,
        expected_bytes=sum(x["size"] for x in parts),
        expected_pages=book.get("pages"),
        expected_hash=book.get("sha256"),
        filename=filename,
        stage=stage,
        subject=subject,
        grade=book.get("grade"),
        volume=book.get("volume"),
        system="五四制" if "五•四" in segment or "五四学制" in label else "",
        book_publisher=agency,
        series_label=label,
        upstream_claim=book.get("source"),
        upstream_status=book.get("status"),
        upstream_platform_id=platform_ref(book),
        use_scope=USE,
        rights=source_url(sid, commit, "README.md"),
        focus=focus,
        exclusion="音乐或含音乐的综合艺术，仅留书目" if music else "",
    )
    # 实际存在的首个 Git 对象是定位依据，绝不把合并后的逻辑名伪作一条下载链接。
    return dict(
        source=sid,
        title=title,
        kind=kind,
        role=role,
        detail=detail,
        url=source_url(sid, commit, parts[0]["path"]),
        priority=0
        if focus
        else 1
        if sid == NEW
        else 2
        if subject in PRIORITY or agency == "人民教育出版社"
        else 3,
    )


def manifest(commit, files, raw, sums):
    books = checked_json(raw).get("books")
    if not isinstance(books, list) or not books:
        raise CatalogError("逐册清单为空或结构变化")
    declared = {}
    for line in sums.decode("utf-8-sig").splitlines():
        sha, _, name = line.partition("  ")
        if not HASH.fullmatch(sha) or not path_ok(name) or name in declared:
            raise CatalogError("SHA256SUMS 格式不符或重复")
        declared[name] = sha
    found = set()
    used = set()
    result = []
    for book in books:
        if not isinstance(book, dict):
            raise CatalogError("逐册字段缺失")
        path = book.get("path")
        if (
            not path_ok(path)
            or not path.lower().endswith(".pdf")
            or path in found
            or len(path.split("/")) < 4
            or path.split("/")[0] not in STAGES
            or path.split("/")[:2] != [book.get("stage"), book.get("subject")]
            or not isinstance(book.get("edition"), str)
            or not book["edition"].strip()
            or not isinstance(book.get("sha256"), str)
            or declared.get(path) != book["sha256"]
            or any(type(book.get(k)) is not int or book[k] <= 0 for k in ("bytes", "pages"))
            or any(
                k in book and book[k] is not None and not isinstance(book[k], str)
                for k in ("volume", "source", "status", "platform_url")
            )
            or (book.get("grade") is not None and type(book["grade"]) is not int)
        ):
            raise CatalogError("书目行重复、关键字段变化或全文件校验值冲突")
        names = book.get("parts")
        if names is not None:
            if (
                not isinstance(names, list)
                or len(names) < 2
                or names != [path + ".part" + str(i + 1) for i in range(len(names))]
            ):
                raise CatalogError("分片次序、编号或原名不符")
        else:
            names = [path]
        if any(s not in files or s in used or not files[s]["size"] for s in names):
            raise CatalogError("清单与 Git 树不符或分片重复")
        parts = [files[s] for s in names]
        if sum(x["size"] for x in parts) != book["bytes"]:
            raise CatalogError("分片合计长度不符")
        found.add(path)
        used.update(names)
        result.append(entry(NEW, commit, path, parts, book))
    if found != set(declared) or any(
        s not in used and s.split("/")[0] in STAGES and re.search(r"\.pdf(?:\.part\d+)?$", s, re.I)
        for s in files
    ):
        raise CatalogError("目录、校验清单与 Git 树未逐册对应")
    return result


def school_tree(commit, files):
    groups = defaultdict(dict)
    for name, e in files.items():
        if name.split("/")[0] not in STAGES:
            continue
        m = re.fullmatch(r"(.+\.pdf)(?:\.([1-9]\d*))?", name, re.I)
        if not m:
            if re.search(r"\.pdf\.(?:\d|part)", name, re.I):
                raise CatalogError("分片命名方式变化")
            continue
        path = m[1]
        parent, filename = path.rsplit("/", 1)
        if parent.endswith("_merge_folder"):
            if not m[2] or parent.split("/")[-1] != filename + "_merge_folder":
                raise CatalogError("合并目录与分片名称冲突")
            path = parent.rsplit("/", 1)[0] + "/" + filename
        number = int(m[2] or 0)
        if len(path.split("/")) < 4 or number in groups[path] or not e["size"]:
            raise CatalogError("学段目录层级、长度或分片编号异常")
        groups[path][number] = e
    if not groups:
        raise CatalogError("未发现学段 PDF，请核对目录结构")
    rows = []
    for path, group in groups.items():
        # 同一仓库可同时保留整文件和分片，两条出处分别验字节，不能拼到一起。
        if 0 in group:
            rows.append(entry(TAP, commit, path, [group.pop(0)]))
        if not group:
            continue
        ns = sorted(group)
        if len(ns) < 2 or ns != list(range(1, len(ns) + 1)):
            raise CatalogError("有缺片 " + path)
        rows.append(entry(TAP, commit, path, [group[n] for n in ns]))
    return rows


def unified(commit, files):
    """仅解析有学制标注的统编教材。区分世界史、中国史及同年级不同分册。"""
    pattern = re.compile(
        r"全国统一\s*[•·]\s*初中(历史|道法|语文)【电子课本】/人教版【五四制】课本/"
        r"(?:最新)?【人教54制】([6-9])年级(中国历史|世界历史|语文|道法)(?:课本)?[•·]"
        r"(第[一二三四五六]册|上册|下册|全一册)\.pdf"
    )
    out = []
    seen = set()
    for path, part in files.items():
        m = pattern.fullmatch(path)
        if not m:
            continue
        section, number, curriculum, volume = m.groups()
        is_history = curriculum.endswith("历史")
        if (
            section != ("历史" if is_history else curriculum)
            or is_history != volume.startswith("第")
            or part["path"] != path
            or part["size"] <= 1024
        ):
            raise CatalogError("统编书名、分册或文件信息冲突")
        grade = "" if is_history else "〇一二三四五六七八九"[int(number)] + "年级"
        course = "道德与法治" if curriculum == "道法" else curriculum
        title = "义务教育教科书（五·四学制） " + course + " " + grade + volume
        if title in seen:
            raise CatalogError("同册有多个文件，需核对版次")
        seen.add(title)
        d = dict(
            via="community",
            repository=REPOS[UNIFIED][0],
            commit=commit,
            git_path=path,
            parts=[part],
            expected_bytes=part["size"],
            expected_pages=None,
            expected_hash=None,
            filename=path.split("/")[-1],
            stage="初中",
            subject="历史" if is_history else course,
            grade=grade,
            volume=volume,
            system="五四",
            book_publisher="人民教育出版社",
            series_label="统编版（五四学制）",
            upstream_claim="仅据路径定位，版本须另验",
            upstream_status="",
            upstream_platform_id="",
            use_scope=USE,
            rights=source_url(UNIFIED, commit),
            focus=False,
            exclusion="",
        )
        out.append(
            dict(
                source=UNIFIED,
                title=title,
                kind="student",
                role="full",
                detail=d,
                url=source_url(UNIFIED, commit, path),
                priority=1,
            )
        )
    if not out:
        raise CatalogError("没有识别出五四制统编分册")
    return out


def media_url(sid, commit, part):
    """只允许公开仓库已核实的 Git LFS 媒体路径。指针中不能指定下载主机。"""
    if (
        sid != HIGH
        or not HASH.fullmatch(part["lfs"])
        or not path_ok(part["path"])
        or not part["path"].endswith(".pdf")
    ):
        raise CatalogError("大文件指针或路径异常")
    return f"https://media.githubusercontent.com/media/{REPOS[sid][0]}/{revision(commit)}/" + quote(
        part["path"]
    )


def senior(commit, files, metadata):
    """按科目和书系列出高中用书。图册、教师资料和跨学科文件不进入采集计划。"""
    from .adoption import MAIN

    allowed = {"语文": "统编版", "历史": "统编版", "思想政治": "统编版"}
    records = []
    for path, part in sorted(files.items()):
        if not path.lower().endswith(".pdf") or MEDIA.search(path) or "图册" in path:
            continue
        if not path_ok(path) or len(path.split("/")) != 3:
            raise CatalogError("高中目录路径改变")
        subject, label, name = path.split("/")
        if subject not in MAIN or not name.startswith("普通高中教科书") or "必修" not in name:
            continue
        if label not in (
            ("人教A版", "人教B版") if subject == "数学" else (allowed.get(subject, "人教版"),)
        ):
            raise CatalogError("非预期的高中书系")
        if subject not in name or path != part["path"]:
            raise CatalogError("高中题名与目录不符")
        p = part
        if part["size"] < 1024:
            raw = metadata(path)
            h = git_hasher(len(raw))
            h.update(raw)
            if h.hexdigest() != part["sha"] or len(raw) != part["size"]:
                raise CatalogError("指针与目录中登记的 Git 对象不符")
            m = re.fullmatch(
                rb"version https://git-lfs\.github\.com/spec/v1\r?\noid sha256:([a-f0-9]{64})\r?\nsize ([1-9][0-9]*)\r?\n?",
                raw,
            )
            if not m or not 1024 <= int(m[2]) < 2**32:
                raise CatalogError("无效的大文件指针")
            p = dict(part, pointer_bytes=len(raw), lfs=m[1].decode("ascii"), size=int(m[2]))
        unit = entry(HIGH, commit, "高中/" + path, [p])
        if unit["kind"] != "student" or unit["role"] != "full":
            continue
        unit["detail"].update(
            git_path=path,
            book_publisher="人民教育出版社",
            expected_hash=p.get("lfs"),
            use_scope="仅供本机教育研究和学习参考，按书内和出版者声明使用，不上传或再分发",
        )
        records.append(unit)
    if not records:
        raise CatalogError("高中目录中未找到主科学生整册")
    return records
