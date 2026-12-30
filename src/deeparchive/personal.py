"""公开提供原件且页首标注请勿外传。只在本库本人明确选择后保留，并记下用途。"""

from . import archive
from .storage import ConfigurationError, digest, dump, now, parse

SCOPE = "书页标记请勿外传。限本人在本机非商业学习，不转发、不上传。"
ADAPTERS = {"community", "keben", "sun_library", "catalog_files"}


def enable(v, term, reason):
    """选择保存在本机索引中，下载页面和文件内容均不得自行开启。"""
    if v.meta("term") != term or not isinstance(reason, str) or not reason.strip():
        raise ConfigurationError("仅接受当前学期本机持有人的明确用途说明")
    data = dict(term=term, personal_only=True, reason=reason.strip(), scope=SCOPE, vault=v.uuid)
    if v.meta("personal:" + term) != dump(data):
        v.setmeta("personal:" + term, dump(data))
        v.event("personal.enabled", term, **data)


def permitted(v, source, term):
    if not term or v.meta("term") != term:
        return False
    rule = parse(v.meta("personal:" + term))
    return bool(
        rule
        and rule.get("personal_only") is True
        and rule.get("term") == term
        and rule.get("reason")
        and rule.get("vault") == v.uuid
        and rule.get("scope") == SCOPE
        and v.scalar("SELECT adapter FROM source WHERE id=? AND access='direct_file'", (source,))
        in ADAPTERS
    )


def reconsider(v, sha, record):
    """只有本工具此前按页首字样搁置的原件能重试，不改变原有拒收记录。"""
    return bool(
        record
        and record.get("restricted") is True
        and record.get("book_hash") == sha
        and record.get("source") in ("KB-PDF", "SUN-SCH")
        and any(s in str(record.get("basis")) for s in ("内部资料请勿外传", "内部资料限制标记"))
        and permitted(v, record["source"], v.meta("term"))
    )


def marked(info, pages):
    if not pages:
        return info
    scope = info.get("use_scope") or ""
    return dict(
        info,
        personal_only=True,
        internal_pages=list(pages),
        use_scope=scope if SCOPE in scope else (SCOPE + " " + scope).rstrip(),
    )


def annotate(v, cid, sha, pages):
    """不修改外部来源快照。候选标注还须在重建索引时对同一摘要的每个来源生效。"""
    c = v.one("SELECT * FROM candidate WHERE id=?", (cid,))
    if (
        not c
        or not permitted(v, c["source_id"], c["term"])
        or not pages
        or len(pages) < 2
        or c["kind"] != "student"
        or c["role"] != "full"
        or c["access"] not in ("community", "public_download")
    ):
        raise ConfigurationError("缺少公开来源、本机用途选择或文件标记")
    info = marked(parse(c["detail"]), pages)
    v.update("candidate", cid, detail=dump(info))
    data = dict(source=c["source_id"], candidate=cid, pages=list(pages), scope=SCOPE, term=c["term"])
    if v.meta("personal:object:" + sha) != dump(data):
        v.event("personal.record", sha, **data)
        v.setmeta("personal:object:" + sha, dump(data))


def withdrawn(v, c, asset, path):
    """只恢复曾因页首标记撤下且与原始清单、下载记录完全相同的文件。"""
    from . import community, community_index

    if (
        not c
        or not asset
        or asset["technical"] != "retired"
        or c["state"] != "restricted"
        or c["access"] != "metadata_only"
        or c["kind"] != "student"
        or c["role"] != "full"
        or not permitted(v, c["source_id"], c["term"])
        or "内部资料请勿外传" not in (c["error"] or "")
    ):
        return []
    sha = asset["hash"]
    d = parse(c["detail"])
    ev = parse(asset["evidence"])
    if (
        v.scalar("SELECT 1 FROM priority_retired WHERE hash=?", (sha,))
        or asset["format"] != "pdf"
        or asset["path"] != archive.object_path(sha, "pdf")
        or "内部资料请勿外传" not in ev.get("reason", "")
        or d.get("via") != "community"
        or d.get("exclusion")
        or v.scalar("SELECT count(*) FROM acquisition WHERE hash=?", (sha,)) != 1
        or not v.scalar(
            """SELECT 1 FROM acquisition WHERE hash=? AND candidate_id=? AND role='full'
                    AND original=1 AND part=1 AND total=1 AND parent IS NULL AND member IS NULL""",
            (sha, c["id"]),
        )
        or not v.scalar(
            """SELECT 1 FROM change_event WHERE kind='community.internal' AND ref=?
                      AND json_extract(detail,'$.sha')=?""",
            (c["id"], sha),
        )
    ):
        return []
    index = community.reload_index(v, c["source_id"])
    records = [
        row
        for row in index["rows"]
        if row["url"] == c["url"]
        and row["title"] == c["title"]
        and row["kind"] == "student"
        and row["role"] == "full"
        and not row["detail"].get("exclusion")
    ]
    if (
        len(records) != 1
        or index["commit"] != d.get("commit")
        or any(
            records[0]["detail"].get(k) != d.get(k)
            for k in ("parts", "repository", "commit", "git_path", "expected_bytes")
        )
        or not path.is_file()
        or path.stat().st_size != asset["bytes"]
        or community_index.verify_stream(path, d["parts"]) != sha
        or archive.inspect_file(path, "pdf") != ("pdf", asset["pages"])
    ):
        return []
    pages = community.internal_notice(path)
    return pages if pages and pages == ev.get("internal_pages") else []


def restore(v, cid, sha, path):
    """经重新下载和完整字节校验，恢复原有归档关系，重新执行内容核验。"""
    c = v.one("SELECT * FROM candidate WHERE id=?", (cid,))
    obj = v.one("SELECT * FROM asset WHERE hash=?", (sha,))
    if (
        not c
        or not obj
        or not path.resolve().is_relative_to(v.home / "staging")
        or path.is_symlink()
        or not path.is_file()
        or path.stat().st_nlink != 1
        or digest(path) != sha
    ):
        raise ConfigurationError("恢复暂存文件不符")
    if (
        obj["technical"] == "passed"
        and v.meta("personal:object:" + sha)
        and v.scalar("SELECT 1 FROM acquisition WHERE candidate_id=? AND hash=?", (cid, sha))
        and digest(v.file(archive.object_path(sha, "pdf"))) == sha
    ):
        return sha
    if not withdrawn(v, c, obj, path):
        raise ConfigurationError("不能恢复旧版、受限来源或没有同一份原始交付凭据的文件")
    archive.stage_copy(v, path, cid, expected=sha, restore_personal=True)
    if digest(v.file(archive.object_path(sha, "pdf"))) != sha or not v.scalar(
        "SELECT 1 FROM asset WHERE hash=? AND technical='passed'", (sha,)
    ):
        raise ConfigurationError("恢复原件回读未通过")
    return sha


def reinstate(v, c, sha, pages):
    v.update("candidate", c["id"], access="community", next_check=None)
    annotate(v, c["id"], sha, pages)
    v.sql("UPDATE asset SET evidence=NULL WHERE hash=?", (sha,))
    v.sql(
        """UPDATE job SET state='done',next_check=NULL,error=NULL,updated=?,checkpoint=?
             WHERE kind='download' AND ref=? AND source_id=? AND term=? AND state='restricted'""",
        (
            now(),
            dump(dict(sha256=sha, personal_only=True, internal_pages=pages)),
            c["id"],
            c["source_id"],
            c["term"],
        ),
    )
    v.event(
        "community.personal_restored", c["id"], sha256=sha, pages=pages, scope=SCOPE, previous=c["error"]
    )
