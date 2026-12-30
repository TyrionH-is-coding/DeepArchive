"""以只读 XML 核对 OFD 文件。只读取已索引正文，忽略签章、批注和交互内容。"""

import posixpath

from defusedxml import ElementTree


def xml(z, path):
    info = z.getinfo(path)
    if info.file_size > 20 * 1024**2 or info.flag_bits & 1:
        raise ValueError("OFD 结构项不可读")
    return ElementTree.fromstring(z.read(info), forbid_dtd=True)


def child(parent, href):
    if not href or href.startswith("//") or "\\" in href or ":" in href or ".." in href.split("/"):
        raise ValueError("OFD 内部路径异常")
    return posixpath.normpath(
        href.lstrip("/") if href.startswith("/") else posixpath.join(posixpath.dirname(parent), href)
    )


def documents(z):
    if (
        len(z.infolist()) > 20000
        or sum(i.file_size for i in z.infolist()) > 1024**3
        or len(set(z.namelist())) != len(z.infolist())
    ):
        raise ValueError("OFD 容器有异常")
    root = xml(z, "OFD.xml")
    if root.tag.rpartition("}")[-1] != "OFD":
        raise ValueError("OFD 根节点异常")
    pages = []
    for d in root.findall("./{*}DocBody/{*}DocRoot"):
        doc = child("OFD.xml", (d.text or "").strip())
        for p in xml(z, doc).findall("./{*}Pages/{*}Page"):
            link = child(doc, p.get("BaseLoc"))
            z.getinfo(link)
            pages.append(link)
    if not pages:
        raise ValueError("OFD 无正文")
    return pages


def inspect_notice(path):
    import re
    import zipfile

    with zipfile.ZipFile(path) as z:
        sections = []
        for n, name in enumerate(documents(z), 1):
            page = xml(z, name)
            text = "".join(x.text or "" for x in page.findall(".//{*}TextCode"))
            sections.append(
                dict(
                    page=n,
                    text_length=len(text),
                    mentions_table=bool(re.search("附件|汇总表", text)),
                    price_heading=bool(re.search("册次|出版单位|书名|零售价格.+元", text)),
                    images=len(page.findall(".//{*}ImageObject")),
                )
            )
        embedded = [
            i.filename
            for i in z.infolist()
            if re.search(r"(?:^|/)Attachments?(?:/|\.)|\.(?:xls[x]?|pdf|doc[x]?)$", i.filename, re.I)
        ]
    return dict(pages=sections, embedded=embedded, method="仅解析 OFD 页索引和正文，未核验电子签章")
