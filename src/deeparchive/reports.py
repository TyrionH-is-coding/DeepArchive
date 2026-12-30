"""可移动的本地报告、完成记录、运行历史及交接。"""

import shutil

from .acceptance import STATES, acceptance, write_acceptance
from .export import exports
from .query import Library, status
from .shelf import display, rebuild, template
from .storage import atomic, atomic_replace, compress_copy, dump, local, now, parse, space, uid


def progress_receipt(v, term):
    run = v.one("SELECT * FROM run ORDER BY started DESC LIMIT 1") or {}
    pending = dict(v.sql("SELECT state,count(*) FROM job WHERE term=? GROUP BY state", (term,)))
    running = v.all("SELECT id,kind,source_id,lease FROM job WHERE state='running'")
    remaining = sum(pending.get(k, 0) for k in ("running", "queued", "paused"))
    progress = {
        "run_id": run.get("id"),
        "at": now(),
        "term": term,
        "state": run.get("state"),
        "exit_code": run.get("exit_code"),
        "active": running,
        "queue": pending,
        "remaining": remaining,
        "disk": space(v.home, v.cfg),
    }
    atomic(v.file("state/checkpoint.json"), dump(progress))
    lines = [
        "# DeepArchive 运行交接",
        "",
        f"更新时间 {local()}　学期 {term}",
        f"周期 {run.get('id') or '未启动'}　状态 {run.get('state')}　退出码 {run.get('exit_code')}",
        f"可续工作 {remaining} 项，当前运行 {len(running)} 项。",
        "",
        "任务记录、剩余原因与复查时间见 reports/latest/tasks.csv。传输日志位于 logs/collection.log。",
        "",
        "## 可用模块",
        "",
        "来源发现、下载续传、对象存储、目录解析、版本匹配、复核、书架、导出、只读接口与索引备份。验证范围以本地验收文件为准。",
        "",
        "## 继续操作",
        "",
        "在项目目录运行 .\\scripts\\Run.ps1 -NoOpen。断网时追加 -Offline。",
        "",
        "## 活动任务",
        "",
        dump(running),
        "",
        "## 按状态汇总",
        "",
        dump(pending),
    ]
    records = v.file("reports/latest/acceptance.json")
    if records.exists():
        a = parse(records.read_text(encoding="utf-8"))
        lines.extend(["", "## 最近一次验收", f"测量于 {local(a['measured_at'])}"])
        for result in a["results"].values():
            lines.append(
                f"- {result['title']}　{STATES[result['status']]}　" + "，".join(result["blockers"])
            )
        lines.extend(
            [
                "",
                "本地实收",
                dump(a["results"]["archive"]["counts"]),
                "",
                "验证记录",
                dump(a["results"]["software"]["evidence"]),
            ]
        )
    atomic(v.file("state/handoff.md"), "\n".join(lines) + "\n")
    return progress


def summary(s):
    lib = s["library"]
    cov = s["coverage"]
    run = s["run"]
    main = s.get("priority")
    head = []
    if main:
        c = main["coverage"]
        head = [
            f"新版主科书架　目标 {main['goals']} 册，已核 {c.get('current', 0)} 册，有候选待核 {c.get('review', 0)} 册，未收新版 {c.get('missing', 0)} 册。",
            f"另有出版社直接补收 {main.get('publisher_extra', 0)} 册，国家修订目录补收 {main.get('revision_extra', 0)} 册，选用目录补收 {main.get('selection_extra', 0)} 册。合计可用整册 {main['available']} 册，共 {main['pages']:,} 页。已移除旧版 {main['removed']} 份。入口 shelf/index.html。",
            "下列为全库档案与地区应收记录，分母和核验条件单独计算。",
            "",
        ]
    return "\n".join(
        [
            "# DeepArchive 本机采集摘要",
            "",
            *head,
            f"学生教材原始 PDF 已核验 {lib['student']} 册、教参 {lib['teacher']} 册、课标 {lib['standard']} 份、其他 PDF {lib['other_pdf']} 份，馆藏 {lib['bytes']:,} 字节，{lib['unprotected_pdf']} 份 PDF 未备份。",
            f"{s['term']}　已确认应收 {cov['denominator']} 项，原始 PDF 到位 {cov['original_pdf']} 项，版本已核 {cov['verified_pdf']} 项。全国覆盖率 {cov['confidence']}。",
            f"可读 PDF 合计 {lib['pdf']} 份。已排除 {lib['excluded']} 个范围外对象，技术库共 {lib['all_objects']} 个对象。",
            "",
            f"最近周期 {run.get('id')}　状态 {run.get('state')}　退出码 {run.get('exit_code')}　到期或处理中 {s['due']} 项。",
            f"来源登记 {s['sources']['registered']} 项，曾成功 {s['sources']['success']} 项，当前受限 {s['sources']['restricted']} 项。",
            "出版者在售、校级征订、历史学期和各地实际选用分层保存。无独立页数参考时，核验只说明未发现阻断异常。",
            "GitHub 与索引备份均不含原件。"
            + (
                "仅本机一份，硬盘损坏可能丢失。"
                if lib["unprotected_objects"]
                else "请定期核对独立盘副本。"
            ),
            "",
            "核对依据见 objects.csv、targets.csv、inventory.jsonl、survey.csv、pdf-tasks.csv 与 acceptance.json。",
            "下次运行 .\\scripts\\Run.ps1 -NoOpen。",
            "",
        ]
    )


def report(v, *, history=False, light=False):
    lib = Library(v)
    s = status(v, lib)
    s["inbox_bytes"] = int(v.meta("inbox_bytes", "0"))
    latest = v.file("reports/latest")
    run = s["run"]
    data = display(v, lib, s)
    for row in data["history"]:
        row["has_report"] = v.file("reports/runs/" + row["id"] + "/index.html").is_file()
    exports(v, latest, lib, s, detailed=not light)
    from .baseline import read_baseline

    base = read_baseline(v, s["term"])
    headline = ""
    if base and not light:
        from .discovery_reports import write

        headline = write(v, lib, base, s, latest)
    data["discovery"] = bool(base and (latest / "discovery.html").is_file())
    if not base or not light or not (latest / "run-summary.md").exists():
        atomic(
            latest / "run-summary.md",
            headline + summary(s).replace("# DeepArchive", "## DeepArchive", 1)
            if headline
            else summary(s),
        )
    rebuild(v, lib, s, projection=data)
    if not light:
        record = acceptance(v, lib, s)
        write_acceptance(latest, record)
        if history and run.get("id") and run.get("ended"):
            folder = v.file("reports/runs/" + run["id"])
            if not (folder / "index.html").exists():
                folder.mkdir(parents=True, exist_ok=True)
                for path in latest.iterdir():
                    if (
                        (
                            path.suffix in (".json", ".jsonl", ".csv", ".md")
                            or path.name == "discovery.html"
                        )
                        and path.is_file()
                        and not path.is_symlink()
                    ):
                        if path.name == "inventory.jsonl":
                            tmp = folder / (".inventory-" + uid())
                            try:
                                compress_copy(path, tmp)
                                atomic_replace(tmp, folder / "inventory.jsonl.gz")
                            finally:
                                tmp.unlink(missing_ok=True)
                        else:
                            shutil.copyfile(path, folder / path.name)
                archived = {**data, "compressed_inventory": True}
                atomic(folder / "index.html", template(archived, "report", "../../../"))
                if data["history"]:
                    data["history"][0]["has_report"] = True
    atomic(latest / "index.html", template(data, "report", "../../"))
    if not v.readonly:
        progress_receipt(v, s["term"])
    return latest / "index.html"
