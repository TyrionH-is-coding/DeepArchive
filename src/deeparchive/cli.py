"""DeepArchive 原生命令行。离线操作不需要 uv 或者浏览器服务。"""

import argparse
import json
import math
import platform
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__, engine, jobs, query, sources
from .catalog import publisher_ledger
from .storage import (
    DEFAULT_TERM,
    ROOT,
    ConfigurationError,
    Pause,
    Vault,
    dump,
    local,
    location,
    nearest,
    preferences,
    safe_root,
    settings,
    space,
    uid,
)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ConfigurationError(message)


def positive(text):
    n = float(text)
    if not math.isfinite(n) or n <= 0:
        raise argparse.ArgumentTypeError("请输入正数")
    return n


def count(text):
    if not str(text).isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError("数量必须是正整数")
    return int(text)


def semester(text):
    if not re.fullmatch(r"\d{4}-(spring|autumn)", text):
        raise argparse.ArgumentTypeError("学期格式为 YYYY-spring 或 YYYY-autumn")
    return text


def filters(parser):
    for name in sorted(query.FILTERS - {"q", "has_pdf", "counted"}):
        parser.add_argument("--" + name)
    for name in ("has_pdf", "counted"):
        parser.add_argument(
            "--" + name.replace("_", "-"), action=argparse.BooleanOptionalAction, default=None
        )


def arguments(argv):
    common = Parser(add_help=False, allow_abbrev=False)
    common.add_argument("--home", metavar="目录", help="显式指定本地资料目录。init 或 run 将记住选择")
    common.add_argument("--json", action="store_true", help="输出 UTF-8 JSON")
    common.add_argument(
        "--offline", action="store_true", help="完全断网执行，停用本地模型。serve 仍监听回环地址"
    )
    opts, remaining = common.parse_known_args(argv)
    root = Parser(
        prog="deeparchive",
        description="本机资料归档与离线书架。各命令均可附加 --home、--offline 和 --json。",
        parents=[common],
        allow_abbrev=False,
        epilog="示例　deeparchive search '七年级 数学 上册' --has-pdf",
    )
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True, metavar="命令")

    def sub(name, desc, sample="", parent=commands):
        example = sample or name
        return parent.add_parser(
            name,
            help=desc,
            description=desc,
            allow_abbrev=False,
            epilog="示例　deeparchive " + example + "　　通用选项 --home 目录、--offline、--json",
        )

    sub("doctor", "离线检查运行环境与路径，不建库。")
    p = sub("demo", "离线生成独立演示资料及报告，重复对账，不改正式库。", "demo --no-open")
    p.add_argument("--to", help="独立空目录，默认创建临时目录")
    p.add_argument("--no-open", action="store_true")
    p = sub("init", "离线初始化、迁移并记住本地资料库，不下载。", "init --term 2026-autumn")
    p.add_argument("--term", type=semester)
    for name, desc in [
        ("plan", "只读预览全国计划和磁盘预算，不联网。"),
        ("run", "联网采集与核验，写入本地库。--offline 只导入和巡检。"),
        ("discover", "联网发现目录和附件，写入本地库。--offline 处理本地收件箱。"),
        ("resolve", "联网补查缺口、目录与候选，写入本地库。--offline 仅本地配对。"),
    ]:
        p = sub(name, desc, name + " --profile national --term 2026-autumn")
        p.add_argument("--profile", choices=["national"], default="national")
        p.add_argument("--term", type=semester)
        p.add_argument("--catalog-only", action="store_true", help="仅排查目录，保留正文任务")
        p.add_argument("--max-files", type=count, help="本轮新增文件上限，默认不限")
        p.add_argument("--max-mib", type=positive, help="本轮传输量上限，默认不限")
        if name != "plan":
            p.add_argument("--scheduled", action="store_true", help="只使用已登记的库，尊重手动暂停")
            p.add_argument("--open", action="store_true", help="打开本地进度报告")
    from .keben import SECTIONS

    p = sub("reading-links", "校验国家平台逐册入口，只用公开目录元数据。", "reading-links --refresh")
    p.add_argument("--term", type=semester)
    p.add_argument("--refresh", action="store_true", help="更新目录与书架。默认仅校验库内快照")
    p = sub("menu-files", "核对公开目录与原件规格，默认只读本地索引。", "menu-files --refresh")
    p.add_argument("--term", type=semester)
    p.add_argument("--refresh", action="store_true", help="重读书目和下载菜单，不执行站点脚本")
    p.add_argument("--collect", action="store_true", help="保存菜单公开交付的主科整册，另核版本")
    p.add_argument("--updates", action="store_true", help="同时检查标称规格和本地不同的已收书目")
    p.add_argument("--id", dest="platform_ids", action="append", help="限定一个国家平台内容编号，可重复")
    p.add_argument("--max-files", type=count)
    p = sub("sun-index", "核对北大附中公开的本站现行整册。默认只校验本地目录。", "sun-index --refresh")
    p.add_argument("--term", type=semester)
    p.add_argument("--refresh", action="store_true", help="重读公开目录并验证所有分组分页")
    p.add_argument("--collect", action="store_true", help="按缺册、待核顺序保存本站公开原件并重建书架")
    p.add_argument(
        "--updates", action="store_true", help="同时列出或收取已覆盖书目的不同文件，供正文核对"
    )
    p.add_argument("--max-files", type=count)
    p = sub("book-index", "核对公开主科书目。默认只读本机。", "book-index --section shuxue --refresh")
    p.add_argument("--term", type=semester)
    p.add_argument("--section", action="append", choices=tuple(SECTIONS), help="只核对指定学科，可重复")
    p.add_argument(
        "--refresh", action="store_true", help="刷新公开书目，配合 --offline 时仅校验本地快照"
    )
    p.add_argument("--detail", metavar="ID", help="核对单一学科目录中的一条书目")
    p.add_argument(
        "--receive", action="store_true", help="获取 --detail 点选的一册公开 PDF，完成后重建索引"
    )
    p = sub("priority", "按当季目标和书内证据重建主科书架，默认不联网。", "priority --scan --offline")
    p.add_argument("--term", type=semester)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="预览可定向获取的主科书单和传输量")
    mode.add_argument("--collect", action="store_true", help="按优先级收取整册，核读后重建书架")
    mode.add_argument("--scan", action="store_true", help="重新核对变动原件的摘要和逐页渲染记录")
    p.add_argument(
        "--refresh", action="store_true", help="更新社区书目。添加 --offline 仅重读已封存目录"
    )
    p.add_argument(
        "--repository",
        action="append",
        choices=["GH-NEW", "GH-TAP", "GH-HIGH", "GH-SH", "GH-WB"],
        help="仅处理选定项目，可重复指定。不恢复旧队列",
    )
    p.add_argument("--max-files", type=count)
    p.add_argument("--max-mib", type=positive)
    p.add_argument("--open", action="store_true", help="完成后打开新版主科书架")
    p = sub(
        "investigate",
        "按冻结口径核对电子教材入口、核价、原件和版本。",
        "investigate --phase reconcile --offline",
    )
    p.add_argument("--term", type=semester)
    p.add_argument(
        "--phase",
        required=True,
        choices=[
            "freeze",
            "seed",
            "focus",
            "expand",
            "merge",
            "public",
            "products",
            "school",
            "community",
            "note",
            "audit",
            "reconcile",
            "full",
        ],
    )
    p.add_argument("--site", choices=["all", "pep", "smartedu", "wenxuan", "products"], default="all")
    p.add_argument("--seed", type=Path, help="逐册 CSV，可选，不提供时仍独立采集")
    p.add_argument("--sha256", help="逐册 CSV 预期校验值")
    p.add_argument(
        "--apply", action="store_true", help="提交种子清单，或核对社区目录并保存原件。默认仅预览"
    )
    p.add_argument(
        "--repository",
        choices=["GH-NEW", "GH-TAP", "GH-HIGH", "GH-SH", "GH-WB"],
        help="仅处理所选社区项目。默认核对中小学两库",
    )
    p.add_argument("--trace", help="已封口的本地浏览批次编号")
    p.add_argument("--notes", type=Path, help="本地版本或原表核读 JSON")
    p.add_argument(
        "--school-teaching",
        action="store_true",
        help="已核对站点声明并确认仅用于本人所在学校教学。仅对 school 阶段生效",
    )
    p.add_argument("--list-only", action="store_true", help="五组测试仅取目录，不点击阅读器")
    p.add_argument("--fresh", action="store_true", help="重新检查所有 PDF 字节和首尾页")
    p.add_argument("--refresh", action="store_true", help="复查未到期的公开网页，跳过受限页")
    p.add_argument("--open", action="store_true", help="完成后打开本机资源发现报告")
    p = sub("status", "离线只读查看馆藏、运行与缺口。", "status --json")
    p.add_argument("--term", type=semester)
    p = sub("report", "离线重算报告和书架，只写入本地视图。", "report --open")
    p.add_argument("--open", action="store_true")
    p = sub("acceptance", "离线复查本地验收证据并生成摘要，未全通过返回 2。", "acceptance --json")
    p.add_argument("--to", help="可选额外输出到本地新目录")
    p = sub(
        "ingest",
        "离线导入本地目录或文件，保留原文件。试运行只读。",
        "ingest --from 'D:\\待整理教材' --dry-run",
    )
    p.add_argument("--from", dest="source", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--term", type=semester)
    p = sub("verify", "离线巡检所有原件并记录异常，优先从指定过的完整备份修复。", "verify --all")
    p.add_argument("--all", action="store_true", required=True)
    p.add_argument("--no-repair", action="store_true")
    p = sub("search", "离线只读检索，可筛选任意学期和特定版次。", "search '七年级 数学 上册' --has-pdf")
    p.add_argument("q", nargs="?")
    filters(p)
    p.add_argument("--limit", type=count, default=30)
    p.add_argument("--cursor")
    p = sub("open", "离线打开指定资料或文件 ID 的可读 PDF，不改库。", "open --id 资料ID")
    p.add_argument("--id", required=True)
    p.add_argument("--check", action="store_true", help="只核验字节和可读性，不启动阅读器")
    p = sub("shelf", "离线重建本地书架，不修改原件。", "shelf rebuild --shortcuts")
    p.add_argument("operation", choices=["rebuild"])
    p.add_argument("--shortcuts", action="store_true", help="另生成中文名 .url 快捷方式")
    p = sub(
        "serve", "启动受保护的本机管理与只读查询。管理操作可写入或开始联网采集。", "serve --port 8765"
    )
    p.add_argument("--no-open", action="store_true")
    p.add_argument("--port", type=int, default=8765)
    p = sub("retry", "只把符合条件的失败任务重新排队，下次 run 再联网。", "retry --ocr")
    p.add_argument("--id", help="任务 ID")
    p.add_argument("--source", help="限指定来源 ID")
    p.add_argument("--ocr", action="store_true")
    p = sub("review", "离线查看复核依据，记录决定或撤销。", "review list --limit 20")
    actions = p.add_subparsers(dest="operation", required=True)
    a = sub("list", "离线只读列出待办。", "review list --limit 20", actions)
    a.add_argument("--limit", type=count, default=20)
    a.add_argument("--category")
    a.add_argument("--state", choices=("open", "deferred", "resolved", "all"), default="open")
    for name, desc, sample in [
        ("show", "离线只读查看原值、冲突、书页及决定。", "show 复核ID"),
        (
            "decide",
            "离线记录确认、拒绝、改配、稍后处理或新来源。",
            "decide 复核ID --action confirm --reason 已核实版权页",
        ),
        ("undo", "离线撤销最近一次决定，保留审计记录。", "undo 决定ID --reason 修正误判"),
    ]:
        a = sub(name, desc, "review " + sample, actions)
        a.add_argument("id")
        if name != "show":
            a.add_argument("--reason", required=True)
            a.add_argument("--operator")
        if name == "decide":
            a.add_argument(
                "--action", choices=["confirm", "reject", "reassign", "defer", "source"], required=True
            )
            a.add_argument("--target", help="书目 ID")
            a.add_argument("--source", help="公开来源网址")
            for field in ("isbn", "edition", "printing", "printed_term", "publisher", "variant"):
                a.add_argument("--" + field.replace("_", "-"), help="已按原件复核的出版信息")
    p = sub("sources", "离线查看或新增本库来源。", "sources list")
    actions = p.add_subparsers(dest="operation", required=True)
    sub("list", "离线只读列出已登记入口。", "sources list", actions)
    a = sub(
        "add",
        "离线新增来源，下次 run 在限定路径内访问。",
        "sources add --id XX-01 --url https://school.example/books/ --agency 示例出版社 --access direct_file",
        actions,
    )
    a.add_argument("--id", required=True)
    a.add_argument("--url", required=True)
    a.add_argument("--agency", required=True)
    a.add_argument("--title")
    a.add_argument("--allow", action="append", help="允许的 主机名/目录 前缀，默认仅限入口所在目录")
    a.add_argument("--term", type=semester)
    a.add_argument("--region", default="待核")
    a.add_argument(
        "--level", choices=["national", "province", "city", "school", "publisher"], default="publisher"
    )
    a.add_argument("--access", choices=["direct_file", "metadata_only", "viewer_only"], required=True)
    a.add_argument("--kind", choices=sorted(query.KINDS), default="catalog")
    a.add_argument("--adapter", choices=["index", "notice", "viewer"], default="index")
    a.add_argument("--days", type=count, default=7)
    p = sub(
        "backup",
        "离线创建索引快照或增量原件备份，verify 只校验已有副本。",
        "backup --full --to 'E:\\DeepArchiveBackup'",
    )
    p.add_argument("operation", nargs="?", choices=["verify"])
    p.add_argument("--to", help="完整备份必须显式指定目标目录")
    p.add_argument("--from", dest="source", help="backup verify --from 备份目录")
    p.add_argument("--id", help="指定备份批次 ID")
    p.add_argument("--full", action="store_true")
    p = sub(
        "restore",
        "离线恢复到空目录，强制复验，保留原库登记。",
        "restore --from 'E:\\DeepArchiveBackup' --to 'D:\\新库' --verify",
    )
    p.add_argument("--from", dest="source", required=True)
    p.add_argument("--to", required=True)
    p.add_argument("--id")
    p.add_argument("--index-only", action="store_true", help="明确只恢复元数据，无法还原正文")
    p.add_argument("--verify", action="store_true", help="始终执行复验")
    p = sub(
        "reindex",
        "离线依据原件和逐批清单重建新库，仅恢复基础文件索引。",
        "reindex --from 旧库 --to 新库",
    )
    p.add_argument("--from", dest="source", required=True)
    p.add_argument("--to", required=True)
    p.add_argument("--term", type=semester, default=DEFAULT_TERM)
    p = sub(
        "export",
        "离线写出本机清单或指定原件。匿名摘要只生成文件，不推送。",
        "export --with-files --id 资料ID --to 'D:\\选读'",
    )
    op = p.add_mutually_exclusive_group()
    op.add_argument("--with-files", action="store_true")
    op.add_argument(
        "--public-summary", action="store_true", help="只写仓库 public/coverage-summary.json"
    )
    op.add_argument("--after", type=int, help="从指定增量序号之后开始")
    p.add_argument("--id", action="append", help="选定的资料 ID，可重复")
    p.add_argument("--q")
    p.add_argument("--to", help="本机新目录，带原件时必须指定")
    filters(p)
    p = sub("git-check", "离线只读检查仓库、暂存区和指定历史。", "git-check --history HEAD")
    p.add_argument("--history", help="如 HEAD 或 origin/main..HEAD")
    p.add_argument("--max-mib", type=positive, default=5)
    p.add_argument("--root", type=Path, default=Path.cwd())
    args = root.parse_args(remaining)
    vars(args).update(vars(opts))
    return args


def doctor(home):
    from .verify import ocr_info

    cfg = preferences(home)
    base = nearest(home)
    try:
        with tempfile.NamedTemporaryFile(dir=base, prefix=".deeparchive-") as f:
            f.write(b"read-write")
            f.seek(0)
            writable = f.read() == b"read-write"
    except OSError:
        writable = False
    disk = space(home, cfg)
    db = home / "db/archive.sqlite3"
    identity = {}
    if db.is_file():
        with Vault(home, readonly=True) as current:
            identity = {"uuid": current.uuid, "term": current.meta("term")}
    info = dict(
        version=__version__,
        python=sys.version.split()[0],
        interpreter=sys.executable,
        platform=platform.platform(),
        cpu=platform.machine(),
        mode="本机 CPU",
        home=str(home),
        repository=str(ROOT),
        settings=str(settings()),
        initialized=db.is_file(),
        **identity,
        read_write=writable,
        git_isolated=True,
        disk=disk,
        ocr=ocr_info(),
        timezone="Asia/Shanghai",
        time=local(),
        ai_enabled=bool(cfg["ai"]["enabled"]),
    )
    return info, 3 if not writable else (0 if disk["available"] else 4)


def plan(v, term, args):
    from .survey import jurisdictions

    scopes = jurisdictions()
    rows = v.all(
        "SELECT id,agency,region,access,url,checked,status FROM source WHERE access!='local_import' ORDER BY id"
    )
    n = v.scalar(
        "SELECT count(DISTINCT target_id) FROM target_evidence WHERE term=? AND counted=1", (term,)
    )
    tasks = v.all(
        """SELECT kind,state,count(*) AS count FROM job WHERE term=? AND (state IN ('queued','running','paused') OR next_check<=?) GROUP BY kind,state""",
        (term, query.now()),
    )
    return dict(
        profile=args.profile,
        term=term,
        catalog_only=args.catalog_only,
        offline=args.offline,
        scope=[s["region"] for s in scopes],
        stage=["义务教育", "普通高中"],
        minimum_surveys=2 * len(scopes),
        known_targets=n,
        source_count=len(rows),
        sources=rows,
        publishers=sum(1 for _ in publisher_ledger(v)),
        due=tasks,
        disk=space(v.home, v.cfg),
        estimated_bytes=None,
        estimate="未知，实际大小随来源变化",
        max_files=args.max_files,
        max_mib=args.max_mib,
    )


def select_args(args):
    return {k: getattr(args, k) for k in sorted(query.FILTERS) if getattr(args, k, None) is not None}


def source_command(v, args, term):
    if args.operation == "list":
        return v.all(
            "SELECT id,agency,level,region,term,access,adapter,url,checked,status,next_check FROM source ORDER BY id"
        )
    if not re.fullmatch("[A-Za-z0-9_-]{1,56}", args.id) or v.scalar(
        "SELECT 1 FROM source WHERE id=?", (args.id,)
    ):
        raise ConfigurationError("来源 ID 无效或已存在")
    u = urlsplit(args.url)
    if (
        not u.hostname
        or u.username
        or u.fragment
        or re.search(r"(?i)(token|signature|auth|secret|key)=", u.query)
    ):
        raise ConfigurationError("请提供不含凭证的公开入口")
    p = dict(
        id=args.id,
        agency=args.agency,
        title=args.title or args.agency,
        kind=args.kind,
        region=args.region,
        level=args.level,
        term=term,
        url=args.url,
        access=args.access,
        adapter=args.adapter,
        days=args.days,
        allow=args.allow or [u.hostname + u.path.rpartition("/")[0]],
    )
    sources.register(v, p)
    v.event("source.added", args.id)
    return p


def review_command(v, args):
    from . import review

    if args.operation == "list":
        return v.all(
            """SELECT r.id,r.category,r.state,r.severity,r.reason,r.target_id,r.candidate_id,r.hash,
            c.title,c.source_id,r.updated FROM review r LEFT JOIN candidate c ON c.id=r.candidate_id
            WHERE (?='all' OR r.state=?) AND (? IS NULL OR r.category=?) ORDER BY r.severity,r.created,r.id LIMIT ?""",
            (args.state, args.state, args.category, args.category, args.limit),
        )
    if args.operation == "show":
        return review.show(v, args.id)
    if args.operation == "undo":
        return {"decision": review.undo(v, args.id, args.reason, args.operator)}
    correction = {
        k: getattr(args, k)
        for k in ("isbn", "edition", "printing", "printed_term", "publisher", "variant")
        if getattr(args, k)
    }
    return {
        "decision": review.decide(
            v,
            args.id,
            args.action,
            args.reason,
            target=args.target,
            operator=args.operator,
            source=args.source,
            correction=correction,
        )
    }


def new_folder(dest, home):
    path = safe_root(dest, outside=(home,))
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise ConfigurationError("请使用新的空目录")
    path.mkdir(parents=True, exist_ok=True)
    return path


def export_command(v, args, term):
    from . import export

    conditions = select_args(args)
    if args.with_files:
        if not args.to:
            raise ConfigurationError("导出原件请显式指定 --to")
        return export.with_files(v, args.to, conditions, args.id)
    if args.id or set(conditions) - {"term"}:
        raise ConfigurationError("资料筛选需搭配 --with-files")
    if args.public_summary:
        if args.to:
            raise ConfigurationError("公开摘要位置固定，不接受 --to")
        return {"path": export.public(v, term), "pushed": False}
    if args.after is not None:
        if args.term or not 0 <= args.after <= v.scalar("SELECT coalesce(max(seq),0) FROM change_event"):
            raise ConfigurationError("增量序号超出范围或指定了学期")
    dest = new_folder(args.to, v.home) if args.to else v.file("exports/" + uid())
    dest.mkdir(exist_ok=True, parents=True)
    if args.after is not None:
        end = v.scalar("SELECT coalesce(max(seq),0) FROM change_event")
        rows = v.sql(
            "SELECT seq,at,kind,ref,detail FROM change_event WHERE seq>? AND seq<=? ORDER BY seq",
            (args.after, end),
        )
        export.json_lines(dest / "changes.jsonl", (dict(x) for x in rows))
        return {"path": str(dest / "changes.jsonl"), "cursor": end}
    lib = query.Library(v)
    export.exports(v, dest, lib, query.status(v, lib, term))
    return {"path": str(dest), "cursor": lib.seq}


def run_in_vault(v, args):
    from . import reports, shelf, verify

    cmd = args.command
    term = getattr(args, "term", None) or v.meta("term") or DEFAULT_TERM
    if args.offline:
        v.cfg["ai"]["enabled"] = False
    if cmd == "init":
        return engine.initialize(v, term, remember=True), 0
    if cmd == "reading-links":
        from . import reading_links

        return reading_links.workflow(v, term, refresh=args.refresh and not args.offline)
    if cmd == "menu-files":
        from . import catalog_files

        return catalog_files.workflow(
            v,
            term,
            refresh=args.refresh,
            offline=args.offline,
            collect=args.collect,
            updates=args.updates,
            max_files=args.max_files,
            selected=args.platform_ids,
        )
    if cmd == "sun-index":
        from . import sun_library

        return sun_library.workflow(
            v,
            term,
            refresh=args.refresh,
            offline=args.offline,
            collect=args.collect,
            updates=args.updates,
            max_files=args.max_files,
        )
    if cmd == "book-index":
        from . import book_index

        return book_index.workflow(
            v,
            term,
            sections=args.section,
            detail=args.detail,
            receive_book=args.receive,
            offline=args.offline,
            refresh=args.refresh,
        )
    if cmd == "priority" or (
        cmd == "plan" and v.meta("priority.enabled") == "1" and not args.catalog_only
    ):
        from . import priority_jobs

        if cmd == "plan" or args.plan:
            if cmd == "priority" and args.refresh:
                raise ConfigurationError("预览不修改索引。使用 priority --refresh 更新目录并查看计划")
            return priority_jobs.plan(
                v, term, max_files=args.max_files, repositories=getattr(args, "repository", None)
            ), 0
        return priority_jobs.workflow(
            v,
            term,
            download=args.collect,
            scan=args.scan,
            offline=args.offline,
            refresh=args.refresh,
            repositories=args.repository,
            max_files=args.max_files,
            max_mib=args.max_mib,
            open_report=args.open,
        )
    if cmd == "investigate":
        from .discovery import workflow

        return workflow(v, term, args)
    if cmd in ("run", "discover", "resolve"):
        if args.scheduled and v.meta("paused") == "1":
            raise Pause("资料库由用户暂停，未自动恢复")
        engine.initialize(
            v,
            term,
            remember=cmd == "run"
            and not args.scheduled
            and (args.home is not None or not settings().is_file()),
        )
        code = engine.pipeline(
            v,
            term,
            offline=args.offline,
            only_catalog=args.catalog_only,
            max_files=args.max_files,
            max_mib=args.max_mib,
            op=cmd,
            open_report=args.open,
            resume=not args.scheduled,
        )
        return query.status(v), code
    if cmd == "plan":
        return plan(v, term, args), 0
    if cmd == "status":
        return query.status(v, term=term), 0
    if cmd == "sources":
        return source_command(v, args, term), 0
    if cmd == "review":
        return review_command(v, args), 0
    if cmd == "retry":
        return engine.retry(v, term, job=args.id, ocr=args.ocr, source=args.source), 0
    if cmd == "export":
        return export_command(v, args, term), 0
    if cmd == "search":
        from .api import reader_item

        found = query.Library(v).search(select_args(args), args.cursor, args.limit)
        found["items"] = [{**reader_item(r, True), "relations": r["relations"]} for r in found["items"]]
        return found, 0
    if cmd == "open":
        return shelf.open_item(v, args.id, dry=args.check), 0
    if cmd == "shelf":
        lib = query.Library(v)
        return {"path": str(shelf.rebuild(v, lib, query.status(v, lib), args.shortcuts))}, 0
    if cmd == "report":
        out = reports.report(v)
        if args.open:
            shelf.launch(out)
        return {"path": str(out), "shelf": str(v.file("shelf/index.html"))}, 0
    if cmd == "verify":
        result = verify.verify_all(v, repair=not args.no_repair)
        if result["corrupt"]:
            reports.report(v)
        return result, 2 if result["errors"] else 0
    if cmd == "acceptance":
        from .acceptance import acceptance, write_acceptance

        data = acceptance(v)
        write_acceptance(v.file("reports/latest"), data)
        if args.to:
            write_acceptance(new_folder(args.to, v.home), data)
        return data, 0 if all(d["status"] == "passed" for d in data["results"].values()) else 2
    if cmd == "ingest":
        from .ingest import ingest

        result = ingest(v, args.source, term, dry=args.dry_run)
        if not args.dry_run:
            batch = jobs.Batches(v)
            result["jobs"] = engine.local_queue(v, term, engine.LOCAL, batch, history=True)
            batch.flush()
            engine.rematch(v)
            reports.report(v)
        return result, 2 if result["errors"] else 0
    if cmd == "backup":
        from .backup import backup

        if args.source or args.id:
            raise ConfigurationError("校验已有副本请使用 backup verify")
        return backup(v, args.to, args.full), 0
    raise ConfigurationError("无法识别的命令")


def execute(args):
    cmd = args.command
    if cmd == "git-check":
        from .gitcheck import check

        result = check(args.root, args.history, args.max_mib)
        return result, 0 if result["passed"] else 3
    if cmd == "demo":
        from .demo import demo

        return demo(args.to, not args.no_open), 0
    if cmd == "backup" and args.operation == "verify":
        from .backup import verify_backup

        if not args.source or args.full or args.to:
            raise ConfigurationError("请指定 backup verify --from 目录")
        return verify_backup(args.source, args.id), 0
    if cmd == "restore":
        from .backup import restore

        return restore(args.source, args.to, args.id, index_only=args.index_only), 0
    if cmd == "reindex":
        from .backup import reindex

        info = reindex(args.source, args.to, args.term)
        return info, 2 if info["errors"] else 0
    home = location(args.home)
    if cmd == "doctor":
        return doctor(home)
    if (cmd not in ("init", "run") or getattr(args, "scheduled", False)) and not (
        home / "db/archive.sqlite3"
    ).is_file():
        raise ConfigurationError("资料库不可用，请核对盘符或先 init")
    if cmd == "serve":
        from .api import serve

        if not 0 <= args.port <= 65535:
            raise ConfigurationError("端口无效")
        serve(home, args.port, not args.no_open, offline=args.offline)
        return None, 0
    readonly = (
        cmd in ("plan", "status", "report", "open", "shelf", "search", "acceptance", "export")
        or (cmd == "priority" and args.plan)
        or (cmd == "book-index" and not args.receive and (args.offline or not args.refresh))
        or (
            cmd in ("sun-index", "menu-files")
            and not args.collect
            and (args.offline or not args.refresh)
        )
        or (cmd == "reading-links" and (args.offline or not args.refresh))
        or (cmd in ("sources", "review") and args.operation in ("list", "show"))
        or (cmd == "ingest" and args.dry_run)
        or (cmd == "investigate" and args.phase == "seed" and not args.apply)
    )
    with Vault(home, readonly=readonly) as v:
        if readonly:
            v.sql("BEGIN")
        return run_in_vault(v, args)


def present(args, data):
    if data is None:
        return
    if args.json:
        print(dump(data))
    elif args.command in ("status", "run", "resolve", "discover"):
        from .reports import summary

        print(summary(data))
        if why := (data["run"].get("stats") or {}).get("reason"):
            print("运行中断　" + why)
    elif args.command == "search":
        print(data["message"] or f"找到 {data['total']} 项")
        for r in data["items"]:
            state = (
                "原始 PDF 已核验"
                if r["verified_pdf"]
                else "已有章节或节选，未确认整册"
                if r["has_pdf"]
                and any(f["role"] in ("chapter", "excerpt", "sample") for f in r["files"])
                else "有本地 PDF，版本或分卷待核"
                if r["has_pdf"]
                else "暂无本地 PDF"
            )
            print(
                " · ".join(
                    str(x)
                    for x in (
                        r["title"],
                        r["publisher"] or "出版单位待核",
                        r["volume"],
                        r["edition"] or "版次待核",
                        r["printing"],
                        state,
                    )
                    if x
                )
            )
            print(
                "　资料 ID",
                r["id"],
                "　配套",
                {"paired": "已核配套教参", "known": "已知有教参", "none": "无独立教参"}.get(
                    r.get("companion"), "待核"
                )
                if r["kind"] == "student"
                else "不适用",
                "　缺卷",
                r.get("missing_parts") or ("按章节列出" if r.get("sections") else "未发现"),
            )
            for group in r.get("sections", []):
                print(
                    "　已存单元",
                    f"{group['saved']}/{group['total']}",
                    "　未取得的目录序号",
                    group["missing"] or "无",
                    "　单元齐备不代表整册到位",
                )
            for rel in r.get("relations", []):
                print(
                    "　关联",
                    rel["title"],
                    "已确认" if rel["state"] == "confirmed" else "待核",
                    rel["other"],
                )
            for f in r["files"]:
                if f["format"] == "pdf":
                    print(
                        "　文件",
                        f["id"],
                        f["source_id"],
                        f["acquired"],
                        f["pages"],
                        "页",
                        f["name"] if f["role"] == "chapter" else "",
                    )
        if data["cursor"]:
            print("下一页 --cursor", data["cursor"])
    elif args.command == "acceptance":
        from .acceptance import STATES

        for d in data["results"].values():
            print(d["title"], STATES[d["status"]], "，".join(d["blockers"]))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = arguments(argv)
        data, code = execute(args)
        present(args, data)
        return code
    except KeyboardInterrupt:
        code, message = 2, "用户中断，可按检查点续跑"
    except Pause as exc:
        code, message = 4, str(exc)
    except (ConfigurationError, ValueError, OSError) as exc:
        code, message = 3, str(exc)
    except Exception as exc:
        code, message = 1, "未预期错误 " + type(exc).__name__ + " " + str(exc)[:300]
    print(dump({"error": message, "exit_code": code}) if "--json" in argv else message, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
